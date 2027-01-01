"""Engine builder and connection-creator retry loop."""

from __future__ import annotations

import logging
import time

import pymysql
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import StaticPool

from .secrets import CredentialError

logger = logging.getLogger("backend.db")

MAX_ATTEMPTS = 3
_BACKOFFS = (0.25, 0.5)
_RETRYABLE_ERRNOS = frozenset({2003, 2006, 2013})


def _extract_errno(exc) -> int | None:
    args = getattr(exc, "args", None)
    if args and isinstance(args[0], int):
        return args[0]
    return None


def connect_with_retry(provider, sleep=None, connect=None):
    """Attempt a MySQL connection, retrying per the creator retry policy."""
    sleep_fn = time.sleep if sleep is None else sleep
    connect_fn = pymysql.connect if connect is None else connect

    refreshed = False
    last_error = None

    for attempt in range(MAX_ATTEMPTS):
        creds, version = provider.get_credentials_with_version()
        try:
            connection = connect_fn(
                host=creds.host,
                port=creds.port,
                user=creds.username,
                password=creds.password,
                database=creds.database,
                connect_timeout=2,
                read_timeout=5,
                write_timeout=5,
                charset="utf8mb4",
            )
        except pymysql.err.OperationalError as exc:
            last_error = exc
            errno = _extract_errno(exc)
            if errno == 1045:
                if refreshed:
                    raise
                logger.warning(
                    "MySQL auth failed (errno 1045) on attempt %d/%d; "
                    "refreshing secret and retrying",
                    attempt + 1,
                    MAX_ATTEMPTS,
                )
                try:
                    provider.refresh_if_version(version)
                except CredentialError:
                    raise
                refreshed = True
                if attempt + 1 < MAX_ATTEMPTS:
                    sleep_fn(_BACKOFFS[attempt])
                continue
            if errno in _RETRYABLE_ERRNOS:
                if attempt + 1 < MAX_ATTEMPTS:
                    logger.warning(
                        "MySQL connection error (errno %d) on attempt %d/%d; "
                        "retrying after %.2fs",
                        errno,
                        attempt + 1,
                        MAX_ATTEMPTS,
                        _BACKOFFS[attempt],
                    )
                    sleep_fn(_BACKOFFS[attempt])
                continue
            raise
        except pymysql.err.InterfaceError:
            raise
        except Exception:
            raise
        else:
            if attempt > 0:
                logger.info(
                    "MySQL connection succeeded on attempt %d/%d",
                    attempt + 1,
                    MAX_ATTEMPTS,
                )
            return connection

    raise last_error


def _is_in_memory_sqlite(url: str) -> bool:
    if not url.startswith("sqlite"):
        return False
    parsed = make_url(url)
    return parsed.database in (None, "", ":memory:")


def build_engine(database_url=None, credential_provider=None, sleep=None, connect=None):
    if credential_provider is not None:
        def creator():
            return connect_with_retry(credential_provider, sleep=sleep, connect=connect)

        return create_engine(
            URL.create("mysql+pymysql"),
            creator=creator,
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_size=2,
            max_overflow=3,
            pool_timeout=5,
            hide_parameters=True,
        )

    if database_url is None:
        raise RuntimeError("database_url or credential_provider is required")

    if _is_in_memory_sqlite(database_url):
        return create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

    if database_url.startswith("sqlite"):
        return create_engine(
            database_url,
            connect_args={"check_same_thread": False},
        )

    kwargs = dict(
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=2,
        max_overflow=3,
        pool_timeout=5,
        hide_parameters=True,
    )

    if database_url.startswith(("mysql", "mariadb")):
        url = make_url(database_url)
        query = url.query or {}
        connect_args = {}
        if "connect_timeout" not in query:
            connect_args["connect_timeout"] = 2
        if "read_timeout" not in query:
            connect_args["read_timeout"] = 5
        if "write_timeout" not in query:
            connect_args["write_timeout"] = 5
        if connect_args:
            kwargs["connect_args"] = connect_args

    return create_engine(database_url, **kwargs)
