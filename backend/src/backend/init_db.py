"""One-off database schema bootstrap (python -m backend.init_db)."""

from __future__ import annotations

from sqlalchemy import text

from .config import Settings
from .db import build_engine
from .models import Base
from .secrets import SecretsManagerCredentialProvider

_INIT_DB_LOCK_NAME = "todos_init_db"


def _do_create_all(bind) -> None:
    Base.metadata.create_all(bind=bind)


def init_db(engine=None) -> None:
    owns_engine = engine is None
    if engine is None:
        settings = Settings.from_env()
        if settings.db_secret_arn:
            provider = SecretsManagerCredentialProvider(settings=settings)
            engine = build_engine(credential_provider=provider)
        elif settings.database_url:
            engine = build_engine(database_url=settings.database_url)
        else:
            raise RuntimeError("Neither DB_SECRET_ARN nor DATABASE_URL is configured")

    try:
        if engine.dialect.name == "mysql":
            with engine.connect() as conn:
                lock_result = conn.execute(
                    text(f"SELECT GET_LOCK('{_INIT_DB_LOCK_NAME}', 30)")
                ).scalar()
                if lock_result != 1:
                    raise RuntimeError("could not acquire init_db lock")
                try:
                    _do_create_all(conn)
                finally:
                    conn.execute(text(f"SELECT RELEASE_LOCK('{_INIT_DB_LOCK_NAME}')"))
        else:
            _do_create_all(engine)
    finally:
        if owns_engine:
            engine.dispose()


if __name__ == "__main__":
    init_db()
