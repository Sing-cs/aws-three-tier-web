"""Secrets Manager credential provider with TTL cache and single-flight refresh."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

logger = logging.getLogger("backend.secrets")

COOLDOWN_SECONDS = 30.0

_TRANSIENT_CODES = frozenset(
    {
        "ThrottlingException",
        "Throttling",
        "InternalServiceError",
        "InternalFailure",
        "ServiceUnavailable",
    }
)

_TRANSIENT_ERRORS = (
    EndpointConnectionError,
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
)


class CredentialError(Exception):
    """Raised when credentials cannot be obtained. Carries safe messages only."""


class _TransientError(Exception):
    """Internal: a transient AWS failure that permits stale fallback."""


@dataclass(frozen=True)
class DbCredentials:
    host: str
    port: int
    username: str
    password: str
    database: str


def build_client_config():
    """Botocore Config used for the Secrets Manager client (no profile/static creds)."""
    from botocore.config import Config

    return Config(
        retries={"total_max_attempts": 3, "mode": "standard"},
        connect_timeout=2,
        read_timeout=3,
    )


def _client_error_code(exc: ClientError) -> str | None:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error")
        if isinstance(err, dict):
            return err.get("Code")
    return None


class SecretsManagerCredentialProvider:
    def __init__(self, settings, client=None, clock=None):
        self._settings = settings
        self._client = client
        self._clock = clock if clock is not None else time.monotonic
        self._ttl = settings.db_secret_cache_ttl_seconds
        self._state_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._credentials: DbCredentials | None = None
        self._version = 0
        self._fetched_at: float | None = None
        self._last_failure_at: float | None = None

    def _get_client(self):
        if self._client is None:
            import boto3

            try:
                session = boto3.session.Session()
                self._client = session.client(
                    "secretsmanager",
                    region_name=self._settings.aws_region_or_None,
                    config=build_client_config(),
                )
            except Exception:
                raise CredentialError(
                    "secretsmanager client configuration error"
                ) from None
        return self._client

    def _fetch(self) -> DbCredentials:
        client = self._get_client()
        try:
            response = client.get_secret_value(SecretId=self._settings.db_secret_arn)
        except ClientError as exc:
            code = _client_error_code(exc)
            if code in _TRANSIENT_CODES:
                raise _TransientError(f"secretsmanager transient error: {code}") from None
            raise CredentialError(f"secretsmanager error: {code}") from None
        except _TRANSIENT_ERRORS:
            raise _TransientError("secretsmanager connection error") from None
        except BotoCoreError as exc:
            raise CredentialError(
                f"secretsmanager client error: {type(exc).__name__}"
            ) from None
        except Exception:
            raise CredentialError("secretsmanager error") from None

        secret_string = response.get("SecretString") if isinstance(response, dict) else None
        if secret_string is None:
            raise CredentialError("secret is binary; SecretBinary is not supported") from None
        try:
            data = json.loads(secret_string)
        except (ValueError, TypeError):
            raise CredentialError("secret value is not valid JSON") from None

        return self._parse(data)

    def _parse(self, data) -> DbCredentials:
        if not isinstance(data, dict):
            raise CredentialError("secret value is not a JSON object") from None

        username = data.get("username")
        password = data.get("password")
        host = data.get("host") or self._settings.db_host
        port = data.get("port")

        database = data.get("dbname") or data.get("database")
        if not database:
            database = self._settings.db_name

        for field, value in (
            ("username", username),
            ("password", password),
            ("host", host),
            ("database", database),
        ):
            if value is None or not isinstance(value, str) or not value.strip():
                raise CredentialError(f"{field} is missing") from None

        if port is None:
            if self._settings.db_port is not None:
                port = self._settings.db_port
            else:
                port = 3306
        else:
            if isinstance(port, bool):
                raise CredentialError("port is invalid") from None
            if isinstance(port, str):
                port = port.strip()
                if not port.isdigit():
                    raise CredentialError("port is invalid") from None
                port = int(port)
            if not isinstance(port, int) or not (1 <= port <= 65535):
                raise CredentialError("port is invalid") from None

        return DbCredentials(
            host=host,
            port=port,
            username=username,
            password=password,
            database=database,
        )

    def get_credentials_with_version(self):
        with self._state_lock:
            now = self._clock()
            creds = self._credentials
            if creds is not None:
                fresh = (
                    self._fetched_at is not None
                    and (now - self._fetched_at) < self._ttl
                )
                in_cooldown = (
                    self._last_failure_at is not None
                    and (now - self._last_failure_at) < COOLDOWN_SECONDS
                )
                if fresh and not in_cooldown:
                    return creds, self._version
                if in_cooldown:
                    return creds, self._version
        return self._refresh(forced=False)

    def get_credentials(self) -> DbCredentials:
        creds, _ = self.get_credentials_with_version()
        return creds

    def refresh_if_version(self, observed_version: int) -> DbCredentials:
        with self._refresh_lock:
            with self._state_lock:
                if self._version > observed_version:
                    return self._credentials
            return self._force_refresh()

    def _refresh(self, forced: bool):
        with self._refresh_lock:
            with self._state_lock:
                if not forced:
                    now = self._clock()
                    creds = self._credentials
                    if creds is not None:
                        fresh = (
                            self._fetched_at is not None
                            and (now - self._fetched_at) < self._ttl
                        )
                        in_cooldown = (
                            self._last_failure_at is not None
                            and (now - self._last_failure_at) < COOLDOWN_SECONDS
                        )
                        if fresh and not in_cooldown:
                            return creds, self._version
                        if in_cooldown:
                            return creds, self._version
            try:
                new_creds = self._fetch()
            except _TransientError:
                with self._state_lock:
                    creds = self._credentials
                    if not forced and creds is not None:
                        self._last_failure_at = self._clock()
                        logger.warning(
                            "secret refresh failed transiently; serving cached credentials"
                        )
                        return creds, self._version
                raise CredentialError("secretsmanager service unavailable") from None
            with self._state_lock:
                self._credentials = new_creds
                self._version += 1
                self._fetched_at = self._clock()
                self._last_failure_at = None
                return new_creds, self._version

    def _force_refresh(self) -> DbCredentials:
        try:
            new_creds = self._fetch()
        except _TransientError:
            raise CredentialError("secretsmanager service unavailable") from None
        with self._state_lock:
            self._credentials = new_creds
            self._version += 1
            self._fetched_at = self._clock()
            self._last_failure_at = None
            return new_creds
