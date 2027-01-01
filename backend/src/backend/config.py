"""Frozen application settings resolved from the environment."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

DEFAULT_CACHE_TTL_SECONDS = 3600.0


@dataclass(frozen=True)
class Settings:
    db_secret_arn: str | None = None
    database_url: str | None = None
    db_name: str | None = None
    db_host: str | None = None
    db_port: int | None = None
    aws_region: str | None = None
    db_secret_cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS

    @property
    def aws_region_or_None(self) -> str | None:
        return self.aws_region

    @classmethod
    def from_env(cls, environ: dict | None = None) -> "Settings":
        env = os.environ if environ is None else environ

        def get(key: str) -> str | None:
            value = env.get(key)
            return value if value not in (None, "") else None

        ttl = DEFAULT_CACHE_TTL_SECONDS
        raw_ttl = get("DB_SECRET_CACHE_TTL_SECONDS")
        if raw_ttl is not None:
            try:
                ttl = float(raw_ttl)
            except ValueError:
                raise RuntimeError(
                    "DB_SECRET_CACHE_TTL_SECONDS must be a positive finite number"
                ) from None
            if not math.isfinite(ttl) or ttl <= 0:
                raise RuntimeError(
                    "DB_SECRET_CACHE_TTL_SECONDS must be a positive finite number"
                ) from None

        db_port = None
        raw_port = get("DB_PORT")
        if raw_port is not None:
            stripped = raw_port.strip()
            if not (stripped.isascii() and stripped.isdigit()):
                raise RuntimeError("DB_PORT must be an integer between 1 and 65535")
            db_port = int(stripped)
            if not (1 <= db_port <= 65535):
                raise RuntimeError("DB_PORT must be an integer between 1 and 65535")

        db_secret_arn = get("DB_SECRET_ARN")
        database_url = get("DATABASE_URL")
        if db_secret_arn is None and database_url is None:
            raise RuntimeError("Neither DB_SECRET_ARN nor DATABASE_URL is configured")

        return cls(
            db_secret_arn=db_secret_arn,
            database_url=database_url,
            db_name=get("DB_NAME"),
            db_host=get("DB_HOST"),
            db_port=db_port,
            aws_region=get("AWS_REGION"),
            db_secret_cache_ttl_seconds=ttl,
        )
