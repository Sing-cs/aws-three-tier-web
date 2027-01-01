"""init_db bootstrap tests."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect

import backend.init_db as init_db_module


def test_init_db_sqlite_idempotent(tmp_path):
    db_file = tmp_path / "todos.db"
    url = f"sqlite:///{db_file}"
    engine = create_engine(url)

    init_db_module.init_db(engine=engine)
    init_db_module.init_db(engine=engine)  # second run: no error

    assert inspect(engine).has_table("todos")
    engine.dispose()


def test_init_db_mysql_lock_acquired_then_released(monkeypatch):
    created = []
    monkeypatch.setattr(init_db_module, "_do_create_all", lambda bind: created.append(bind))

    executed = []

    class FakeResult:
        def __init__(self, value):
            self._value = value

        def scalar(self):
            return self._value

    class FakeConn:
        def execute(self, stmt):
            executed.append(str(stmt))
            return FakeResult(1)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeEngine:
        dialect = type("Dialect", (), {"name": "mysql"})()

        def connect(self):
            return FakeConn()

    init_db_module.init_db(engine=FakeEngine())

    assert len(executed) == 2
    assert "GET_LOCK" in executed[0]
    assert "RELEASE_LOCK" in executed[1]
    assert len(created) == 1


def test_init_db_mysql_lock_failure_raises(monkeypatch):
    monkeypatch.setattr(init_db_module, "_do_create_all", lambda bind: None)

    class FakeResult:
        def scalar(self):
            return 0

    class FakeConn:
        def execute(self, stmt):
            return FakeResult()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeEngine:
        dialect = type("Dialect", (), {"name": "mysql"})()

        def connect(self):
            return FakeConn()

    with pytest.raises(RuntimeError):
        init_db_module.init_db(engine=FakeEngine())
