"""Secrets Manager credential provider tests."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import EndpointConnectionError, NoCredentialsError

from backend.secrets import (
    CredentialError,
    SecretsManagerCredentialProvider,
    build_client_config,
)
from tests.fakes import (
    DATABASE_KEY_SECRET_JSON,
    DBNAME_SECRET_JSON,
    RDS_SECRET_JSON,
    FakeClock,
    FakeSecretsClient,
    make_client_error,
    make_settings,
)


def make_provider(secret_string=RDS_SECRET_JSON, error=None, settings=None, clock=None):
    client = FakeSecretsClient(secret_string=secret_string, error=error)
    return (
        SecretsManagerCredentialProvider(
            settings if settings is not None else make_settings(),
            client=client,
            clock=clock or FakeClock(),
        ),
        client,
    )


# --- parsing ----------------------------------------------------------------


def test_parse_rds_secret_with_db_name_fallback():
    provider, client = make_provider()
    creds, version = provider.get_credentials_with_version()
    assert creds.host == "todos.abc123.ap-southeast-2.rds.amazonaws.com"
    assert creds.port == 3306
    assert creds.username == "master"
    assert creds.password == "not-a-real-password"
    assert creds.database == "todos"  # from DB_NAME fallback
    assert version == 1
    assert client.calls == 1


def test_dbname_override():
    provider, _ = make_provider(secret_string=DBNAME_SECRET_JSON)
    creds, _ = provider.get_credentials_with_version()
    assert creds.database == "custom_db"
    assert creds.port == 3306  # numeric string "3306" parsed


def test_database_key_override():
    provider, _ = make_provider(secret_string=DATABASE_KEY_SECRET_JSON)
    creds, _ = provider.get_credentials_with_version()
    assert creds.database == "custom_db"


def test_missing_database_raises():
    provider, _ = make_provider(
        secret_string=json.dumps(
            {"username": "u", "password": "p", "host": "h", "port": 3306}
        ),
        settings=make_settings(db_name=None),
    )
    with pytest.raises(CredentialError) as excinfo:
        provider.get_credentials_with_version()
    assert "database" in str(excinfo.value)


def test_port_validation():
    good = json.dumps({"username": "u", "password": "p", "host": "h", "port": "3306"})
    provider, _ = make_provider(secret_string=good)
    assert provider.get_credentials_with_version()[0].port == 3306

    for bad_port in ("abc", 0, 70000, -1):
        secret = json.dumps(
            {"username": "u", "password": "p", "host": "h", "port": bad_port}
        )
        provider, _ = make_provider(secret_string=secret)
        with pytest.raises(CredentialError) as excinfo:
            provider.get_credentials_with_version()
        assert "port" in str(excinfo.value)


def test_db_host_env_fallback_when_secret_lacks_host():
    secret = json.dumps({"username": "master", "password": "pw"})
    provider, _ = make_provider(
        secret_string=secret,
        settings=make_settings(db_host="todos.rds.amazonaws.com"),
    )
    creds, _ = provider.get_credentials_with_version()
    assert creds.host == "todos.rds.amazonaws.com"
    assert creds.port == 3306
    assert creds.database == "todos"


def test_secret_host_takes_precedence_over_db_host():
    secret = json.dumps(
        {"username": "master", "password": "pw", "host": "secret-host.internal"}
    )
    provider, _ = make_provider(
        secret_string=secret,
        settings=make_settings(db_host="env-host.internal"),
    )
    creds, _ = provider.get_credentials_with_version()
    assert creds.host == "secret-host.internal"


def test_empty_secret_host_falls_back_to_db_host():
    secret = json.dumps(
        {"username": "master", "password": "pw", "host": ""}
    )
    provider, _ = make_provider(
        secret_string=secret,
        settings=make_settings(db_host="env-host.internal"),
    )
    creds, _ = provider.get_credentials_with_version()
    assert creds.host == "env-host.internal"


def test_db_port_env_fallback_when_secret_lacks_port():
    secret = json.dumps(
        {"username": "master", "password": "pw", "host": "secret-host.internal"}
    )
    provider, _ = make_provider(
        secret_string=secret,
        settings=make_settings(db_port=3307),
    )
    creds, _ = provider.get_credentials_with_version()
    assert creds.port == 3307


def test_secret_port_takes_precedence_over_db_port():
    secret = json.dumps(
        {
            "username": "master",
            "password": "pw",
            "host": "secret-host.internal",
            "port": 3308,
        }
    )
    provider, _ = make_provider(
        secret_string=secret,
        settings=make_settings(db_port=3307),
    )
    creds, _ = provider.get_credentials_with_version()
    assert creds.port == 3308


def test_default_port_3306_when_secret_and_env_omit_port():
    secret = json.dumps(
        {"username": "master", "password": "pw", "host": "secret-host.internal"}
    )
    provider, _ = make_provider(secret_string=secret, settings=make_settings())
    creds, _ = provider.get_credentials_with_version()
    assert creds.port == 3306


def test_missing_host_in_secret_and_env_raises():
    secret = json.dumps(
        {
            "username": "master",
            "password": "super-secret-value",
            "port": 3306,
        }
    )
    provider, _ = make_provider(secret_string=secret, settings=make_settings())
    with pytest.raises(CredentialError) as excinfo:
        provider.get_credentials_with_version()
    assert str(excinfo.value) == "host is missing"
    assert "super-secret-value" not in str(excinfo.value)


def test_invalid_json_raises():
    provider, _ = make_provider(secret_string="this is not json")
    with pytest.raises(CredentialError):
        provider.get_credentials_with_version()


def test_missing_field_raises():
    provider, _ = make_provider(
        secret_string=json.dumps({"username": "u", "host": "h", "port": 3306})
    )
    with pytest.raises(CredentialError) as excinfo:
        provider.get_credentials_with_version()
    assert "password" in str(excinfo.value)


def test_binary_secret_raises():
    client = FakeSecretsClient()
    # get_secret_value returns no SecretString (binary-only)
    provider = SecretsManagerCredentialProvider(make_settings(), client=client, clock=FakeClock())
    with pytest.raises(CredentialError):
        provider.get_credentials_with_version()


# --- caching ----------------------------------------------------------------


def test_ttl_cache_hit_single_call():
    provider, client = make_provider()
    creds1, v1 = provider.get_credentials_with_version()
    creds2, v2 = provider.get_credentials_with_version()
    assert client.calls == 1
    assert creds1 == creds2
    assert v1 == v2 == 1


def test_ttl_expiry_refetches():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    _, v1 = provider.get_credentials_with_version()
    assert v1 == 1
    clock.advance(3601)
    _, v2 = provider.get_credentials_with_version()
    assert client.calls == 2
    assert v2 == 2


def test_force_refresh():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    provider.get_credentials_with_version()
    assert client.calls == 1

    # observed_version equal to current -> force refresh
    creds = provider.refresh_if_version(1)
    assert client.calls == 2
    assert creds is not None


# --- concurrency ------------------------------------------------------------


def test_concurrent_ttl_refresh_single_aws_call():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    n = 8
    barrier = threading.Barrier(n)

    def worker(_):
        barrier.wait()
        return provider.get_credentials_with_version()

    with ThreadPoolExecutor(max_workers=n) as ex:
        results = list(ex.map(worker, range(n)))

    assert client.calls == 1
    assert all(version == 1 for _, version in results)


def test_concurrent_refresh_if_version_single_aws_call():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    n = 8
    barrier = threading.Barrier(n)

    def worker(_):
        barrier.wait()
        return provider.refresh_if_version(0)

    with ThreadPoolExecutor(max_workers=n) as ex:
        results = list(ex.map(worker, range(n)))

    assert client.calls == 1
    assert all(creds is not None for creds in results)


def test_newer_version_refresh_if_version_zero_calls():
    provider, client = make_provider()
    provider.get_credentials_with_version()
    assert client.calls == 1

    creds = provider.refresh_if_version(0)  # version 1 > 0 -> cached, no AWS call
    assert client.calls == 1
    assert creds is not None


# --- stale fallback / cooldown ---------------------------------------------


def test_stale_fallback_on_transient_error_with_cooldown():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    provider.get_credentials_with_version()  # cache populated

    clock.advance(3601)  # expire
    client.error = make_client_error("ThrottlingException")

    creds, version = provider.get_credentials_with_version()
    assert creds is not None
    assert client.calls == 2

    # during cooldown: no AWS call, stale returned
    clock.advance(10)
    client.error = None
    _, _ = provider.get_credentials_with_version()
    assert client.calls == 2

    # after cooldown: retry AWS and succeed
    clock.advance(25)
    creds, version = provider.get_credentials_with_version()
    assert client.calls == 3
    assert version == 2


def test_stale_fallback_for_botocore_connection_errors():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    provider.get_credentials_with_version()

    clock.advance(3601)
    client.error = EndpointConnectionError(endpoint_url="https://secretsmanager.example")

    creds, _ = provider.get_credentials_with_version()
    assert creds is not None
    assert client.calls == 2


def test_transient_with_no_cache_raises():
    provider, client = make_provider(error=make_client_error("ThrottlingException"))
    with pytest.raises(CredentialError):
        provider.get_credentials_with_version()


# --- fail-fast --------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "AccessDeniedException",
        "ResourceNotFoundException",
        "InvalidRequestException",
        "InvalidParameterException",
        "DecryptionFailure",
        "UnrecognizedClientException",
        "InvalidSignatureException",
    ],
)
def test_fail_fast_client_errors_even_with_cache(code):
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    provider.get_credentials_with_version()

    clock.advance(3601)
    client.error = make_client_error(code)

    with pytest.raises(CredentialError):
        provider.get_credentials_with_version()


def test_no_credentials_error_fails_fast():
    provider, client = make_provider(error=NoCredentialsError())
    with pytest.raises(CredentialError):
        provider.get_credentials_with_version()


def test_forced_refresh_transient_failure_raises():
    clock = FakeClock()
    provider, client = make_provider(clock=clock)
    provider.get_credentials_with_version()

    client.error = make_client_error("ThrottlingException")
    with pytest.raises(CredentialError):
        provider.refresh_if_version(1)


# --- safety -----------------------------------------------------------------


def test_secrets_never_in_exception_text():
    provider, client = make_provider(error=make_client_error("AccessDeniedException"))
    with pytest.raises(CredentialError) as excinfo:
        provider.get_credentials_with_version()
    assert "not-a-real-password" not in str(excinfo.value)
    assert "not-a-real-password" not in repr(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_malformed_secret_does_not_leak_raw_value():
    raw = json.dumps({"username": "u", "password": "super-secret-value"})
    provider, client = make_provider(secret_string=raw + "]]]not-json")
    with pytest.raises(CredentialError) as excinfo:
        provider.get_credentials_with_version()
    assert "super-secret-value" not in str(excinfo.value)


def test_client_config_total_max_attempts():
    cfg = build_client_config()
    assert cfg.retries["total_max_attempts"] == 3
    assert cfg.retries["mode"] == "standard"
    assert cfg.connect_timeout == 2
    assert cfg.read_timeout == 3
