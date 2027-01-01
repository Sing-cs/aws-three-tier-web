"""Shared fakes and helpers for tests (no real AWS, no real secrets)."""

from __future__ import annotations

import json

import pymysql
from botocore.exceptions import ClientError
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from backend.config import Settings
from backend.secrets import DbCredentials

FAKE_SECRET_ARN = (
    "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:test-secret-AbCdEf"
)

# Standard RDS-managed secret shape: no dbname/database (DB_NAME supplies it),
# with extra engine/dbInstanceIdentifier fields that must be ignored.
RDS_SECRET_JSON = json.dumps(
    {
        "username": "master",
        "password": "not-a-real-password",
        "host": "todos.abc123.ap-southeast-2.rds.amazonaws.com",
        "port": 3306,
        "engine": "mysql",
        "dbInstanceIdentifier": "todos-db",
    }
)

DBNAME_SECRET_JSON = json.dumps(
    {
        "username": "master",
        "password": "not-a-real-password",
        "host": "todos.internal",
        "port": "3306",
        "dbname": "custom_db",
    }
)

DATABASE_KEY_SECRET_JSON = json.dumps(
    {
        "username": "master",
        "password": "not-a-real-password",
        "host": "todos.internal",
        "port": 3306,
        "database": "custom_db",
    }
)


def make_settings(**overrides) -> Settings:
    defaults = dict(
        db_secret_arn=FAKE_SECRET_ARN,
        db_name="todos",
        aws_region="ap-southeast-2",
        db_secret_cache_ttl_seconds=3600.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeSecretsClient:
    def __init__(self, secret_string=None, error=None):
        self.secret_string = secret_string
        self.error = error
        self.calls = 0
        self.secret_ids = []

    def get_secret_value(self, SecretId):
        self.calls += 1
        self.secret_ids.append(SecretId)
        if self.error is not None:
            raise self.error
        return {"SecretString": self.secret_string}


def make_client_error(code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "operation failed"}},
        "GetSecretValue",
    )


def make_operational_error(errno=None, message="boom"):
    if errno is None:
        return pymysql.err.OperationalError(message)
    return pymysql.err.OperationalError(errno, message)


class FakeProvider:
    def __init__(self):
        self.creds = DbCredentials(
            host="db.internal",
            port=3306,
            username="app",
            password="fake-password",
            database="todos",
        )
        self.version = 1
        self.refresh_calls = 0
        self.get_calls = 0

    def get_credentials_with_version(self):
        self.get_calls += 1
        return self.creds, self.version

    def refresh_if_version(self, observed_version):
        self.refresh_calls += 1
        self.version += 1
        return self.creds


def broken_engine():
    def creator():
        raise OperationalError("SELECT 1", None, Exception("database is down"))

    return create_engine("sqlite://", creator=creator, poolclass=StaticPool)
