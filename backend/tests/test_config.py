"""Settings resolution tests."""

from __future__ import annotations

import pytest

from backend.config import Settings


def test_secret_mode_from_env():
    s = Settings.from_env(
        {
            "DB_SECRET_ARN": "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:x",
            "AWS_REGION": "ap-southeast-2",
            "DB_NAME": "todos",
        }
    )
    assert s.db_secret_arn == "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:x"
    assert s.database_url is None
    assert s.aws_region == "ap-southeast-2"
    assert s.db_name == "todos"


def test_url_mode_from_env():
    s = Settings.from_env({"DATABASE_URL": "sqlite:///./dev.db"})
    assert s.database_url == "sqlite:///./dev.db"
    assert s.db_secret_arn is None


def test_secret_arn_present_alongside_url_is_stored():
    s = Settings.from_env(
        {"DB_SECRET_ARN": "arn:x", "DATABASE_URL": "sqlite://"}
    )
    assert s.db_secret_arn == "arn:x"
    assert s.database_url == "sqlite://"


def test_neither_mode_raises():
    with pytest.raises(RuntimeError):
        Settings.from_env({})


def test_invalid_ttl_raises():
    with pytest.raises(RuntimeError):
        Settings.from_env({"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": "abc"})
    with pytest.raises(RuntimeError):
        Settings.from_env({"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": "0"})
    with pytest.raises(RuntimeError):
        Settings.from_env({"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": "-5"})


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "NaN", "Infinity"])
def test_non_finite_ttl_raises(value):
    with pytest.raises(RuntimeError):
        Settings.from_env({"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": value})


def test_valid_ttl_float_and_int_accepted():
    s = Settings.from_env(
        {"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": "1800.5"}
    )
    assert s.db_secret_cache_ttl_seconds == 1800.5

    s = Settings.from_env(
        {"DATABASE_URL": "sqlite://", "DB_SECRET_CACHE_TTL_SECONDS": "30"}
    )
    assert s.db_secret_cache_ttl_seconds == 30.0


def test_default_ttl():
    s = Settings.from_env({"DATABASE_URL": "sqlite://"})
    assert s.db_secret_cache_ttl_seconds == 3600.0


def test_blank_env_vars_treated_as_unset():
    with pytest.raises(RuntimeError):
        Settings.from_env({"DB_SECRET_ARN": "", "DATABASE_URL": ""})


def test_db_host_and_port_from_env():
    s = Settings.from_env(
        {
            "DB_SECRET_ARN": "arn:x",
            "DB_HOST": "todos.abc.ap-southeast-2.rds.amazonaws.com",
            "DB_PORT": "3307",
        }
    )
    assert s.db_host == "todos.abc.ap-southeast-2.rds.amazonaws.com"
    assert s.db_port == 3307


def test_db_host_and_port_blank_treated_as_unset():
    s = Settings.from_env(
        {"DB_SECRET_ARN": "arn:x", "DB_HOST": "", "DB_PORT": ""}
    )
    assert s.db_host is None
    assert s.db_port is None


def test_db_host_and_port_default_to_none():
    s = Settings.from_env({"DB_SECRET_ARN": "arn:x"})
    assert s.db_host is None
    assert s.db_port is None


@pytest.mark.parametrize("value", ["1", "3306", "65535", " 3306 "])
def test_valid_db_port_accepted(value):
    s = Settings.from_env({"DATABASE_URL": "sqlite://", "DB_PORT": value})
    assert s.db_port == int(value.strip())


@pytest.mark.parametrize(
    "value", ["abc", "0", "65536", "-1", "3306.0", "   ", "3 306", "+3306"]
)
def test_invalid_db_port_raises(value):
    with pytest.raises(RuntimeError) as excinfo:
        Settings.from_env({"DATABASE_URL": "sqlite://", "DB_PORT": value})
    assert str(excinfo.value) == "DB_PORT must be an integer between 1 and 65535"
    if value.strip():
        assert value not in str(excinfo.value)
