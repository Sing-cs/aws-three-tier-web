"""Engine builder and connection-creator retry tests."""

from __future__ import annotations

import logging

import pymysql
import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from backend.db import build_engine, connect_with_retry
from backend.models import Todo
from backend.secrets import CredentialError
from tests.fakes import FakeProvider, make_operational_error


def test_1045_refreshes_once_then_succeeds():
    provider = FakeProvider()
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise make_operational_error(1045)
        return "connection"

    sleeps = []
    result = connect_with_retry(provider, sleep=sleeps.append, connect=connect)
    assert result == "connection"
    assert provider.refresh_calls == 1
    assert sleeps == [0.25]
    assert provider.get_calls == 2


def test_persistent_1045_refreshes_once_then_raises():
    provider = FakeProvider()

    def connect(**kwargs):
        raise make_operational_error(1045)

    with pytest.raises(pymysql.err.OperationalError):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)
    assert provider.refresh_calls == 1
    assert provider.get_calls == 2


def test_1045_refresh_failure_raises():
    class FailingProvider(FakeProvider):
        def refresh_if_version(self, observed_version):
            self.refresh_calls += 1
            raise CredentialError("secretsmanager error: AccessDeniedException")

    provider = FailingProvider()

    def connect(**kwargs):
        raise make_operational_error(1045)

    with pytest.raises(CredentialError):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)
    assert provider.refresh_calls == 1


@pytest.mark.parametrize("errno", [2003, 2006, 2013])
def test_retryable_errnos_retried_without_refresh(errno):
    provider = FakeProvider()
    attempts = []

    def connect(**kwargs):
        attempts.append(kwargs)
        if len(attempts) < 3:
            raise make_operational_error(errno)
        return "connection"

    sleeps = []
    result = connect_with_retry(provider, sleep=sleeps.append, connect=connect)
    assert result == "connection"
    assert provider.refresh_calls == 0
    assert sleeps == [0.25, 0.5]


@pytest.mark.parametrize("errno", [1044, 1049, 1040])
def test_fatal_errnos_not_retried(errno):
    provider = FakeProvider()
    calls = 0

    def connect(**kwargs):
        nonlocal calls
        calls += 1
        raise make_operational_error(errno)

    with pytest.raises(pymysql.err.OperationalError):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)
    assert calls == 1
    assert provider.refresh_calls == 0


def test_string_only_operational_error_not_retried():
    provider = FakeProvider()
    calls = 0

    def connect(**kwargs):
        nonlocal calls
        calls += 1
        raise pymysql.err.OperationalError("connection refused")

    with pytest.raises(pymysql.err.OperationalError):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)
    assert calls == 1


def test_interface_error_not_retried():
    provider = FakeProvider()
    calls = 0

    def connect(**kwargs):
        nonlocal calls
        calls += 1
        raise pymysql.err.InterfaceError("boom")

    with pytest.raises(pymysql.err.InterfaceError):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)
    assert calls == 1


def test_exhaustion_raises_last_error():
    provider = FakeProvider()

    def connect(**kwargs):
        raise make_operational_error(2003)

    sleeps = []
    with pytest.raises(pymysql.err.OperationalError):
        connect_with_retry(provider, sleep=sleeps.append, connect=connect)
    assert sleeps == [0.25, 0.5]
    assert provider.get_calls == 3


def test_connect_kwargs_include_timeouts_and_charset():
    provider = FakeProvider()
    captured = {}

    def connect(**kwargs):
        captured.update(kwargs)
        return "connection"

    connect_with_retry(provider, connect=connect)
    assert captured["host"] == "db.internal"
    assert captured["port"] == 3306
    assert captured["connect_timeout"] == 2
    assert captured["read_timeout"] == 5
    assert captured["write_timeout"] == 5
    assert captured["charset"] == "utf8mb4"


def test_1045_logs_auth_failure_warning(caplog):
    provider = FakeProvider()
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise make_operational_error(1045)
        return "connection"

    with caplog.at_level(logging.WARNING, logger="backend.db"):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)

    assert any(
        "1045" in r.message and "refreshing secret" in r.message
        for r in caplog.records
    )


def test_retryable_errno_logs_warning(caplog):
    provider = FakeProvider()
    attempts = []

    def connect(**kwargs):
        attempts.append(kwargs)
        if len(attempts) < 3:
            raise make_operational_error(2003)
        return "connection"

    with caplog.at_level(logging.WARNING, logger="backend.db"):
        connect_with_retry(provider, sleep=lambda s: None, connect=connect)

    assert any("2003" in r.message and "retrying after" in r.message for r in caplog.records)


# --- build_engine -----------------------------------------------------------


def test_secret_mode_engine_is_mysql():
    engine = build_engine(credential_provider=FakeProvider())
    assert engine.dialect.name == "mysql"
    assert engine.pool.size() == 2


def test_url_mode_in_memory_sqlite_uses_static_pool():
    engine = build_engine(database_url="sqlite://")
    assert isinstance(engine.pool, StaticPool)


def test_mysql_ddl_compiles_with_utf8mb4():
    ddl = str(CreateTable(Todo.__table__).compile(dialect=mysql.dialect()))
    assert "CHARSET=utf8mb4" in ddl
