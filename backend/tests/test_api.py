"""API and health endpoint tests (in-memory SQLite)."""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from backend.app import create_app
from backend.secrets import CredentialError
from tests.fakes import broken_engine


# --- health / liveness ------------------------------------------------------


def test_healthz_ok(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_healthz_ok_even_when_db_broken(client):
    client.app.state.engine = broken_engine()
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_alias_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_alias_ok_even_when_db_broken(client):
    client.app.state.engine = broken_engine()
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_api_health_connected(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": "connected"}


def test_api_health_503_generic_when_db_broken(client):
    client.app.state.engine = broken_engine()
    r = client.get("/api/health")
    assert r.status_code == 503
    assert r.json() == {"status": "unavailable"}
    body = r.text
    assert "OperationalError" not in body
    assert "database is down" not in body
    assert "sqlite" not in body
    assert "host" not in body


def test_api_health_logs_exception(caplog, client):
    client.app.state.engine = broken_engine()
    with caplog.at_level(logging.ERROR):
        client.get("/api/health")
    assert any("health check failed" in rec.message for rec in caplog.records)


# --- todos ------------------------------------------------------------------


def test_empty_list(client):
    r = client.get("/api/todos")
    assert r.status_code == 200
    assert r.json() == []


def test_create_trims_title_and_serializes_utc(client):
    r = client.post("/api/todos", json={"title": "  hello world  "})
    assert r.status_code == 201
    data = r.json()
    assert data["id"] == 1
    assert data["title"] == "hello world"
    assert data["completed"] is False
    assert data["created_at"].endswith("Z")
    assert data["updated_at"].endswith("Z")


def test_create_validation_422(client):
    assert client.post("/api/todos", json={"title": "   "}).status_code == 422
    assert client.post("/api/todos", json={"title": ""}).status_code == 422
    assert client.post("/api/todos", json={"title": "x" * 256}).status_code == 422
    assert client.post("/api/todos", json={"title": "ok", "extra": 1}).status_code == 422


def test_create_boundary_accepted(client):
    r = client.post("/api/todos", json={"title": "x" * 255})
    assert r.status_code == 201
    assert r.json()["title"] == "x" * 255

    r = client.post("/api/todos", json={"title": "  " + "y" * 255 + "  "})
    assert r.status_code == 201
    assert r.json()["title"] == "y" * 255


def test_newest_first(client):
    client.post("/api/todos", json={"title": "first"})
    client.post("/api/todos", json={"title": "second"})
    r = client.get("/api/todos")
    assert r.status_code == 200
    assert [t["title"] for t in r.json()] == ["second", "first"]


def test_patch_persists(client):
    created = client.post("/api/todos", json={"title": "task"}).json()
    tid = created["id"]

    r = client.patch(f"/api/todos/{tid}", json={"completed": True})
    assert r.status_code == 200
    assert r.json()["completed"] is True

    listed = client.get("/api/todos").json()
    assert listed[0]["completed"] is True

    r = client.patch(f"/api/todos/{tid}", json={"completed": False})
    assert r.json()["completed"] is False
    assert client.get("/api/todos").json()[0]["completed"] is False


def test_patch_validation_422(client):
    created = client.post("/api/todos", json={"title": "task"}).json()
    tid = created["id"]

    assert client.patch(f"/api/todos/{tid}", json={}).status_code == 422
    assert client.patch(f"/api/todos/{tid}", json={"title": "x"}).status_code == 422
    assert (
        client.patch(
            f"/api/todos/{tid}", json={"completed": True, "extra": 1}
        ).status_code
        == 422
    )
    # StrictBool: strings are not accepted
    assert client.patch(f"/api/todos/{tid}", json={"completed": "true"}).status_code == 422


def test_patch_and_delete_unknown_id_404(client):
    r = client.patch("/api/todos/9999", json={"completed": True})
    assert r.status_code == 404
    assert r.json() == {"detail": "Todo not found"}

    r = client.delete("/api/todos/9999")
    assert r.status_code == 404
    assert r.json() == {"detail": "Todo not found"}


def test_delete_204_empty_then_gone(client):
    created = client.post("/api/todos", json={"title": "task"}).json()
    tid = created["id"]

    r = client.delete(f"/api/todos/{tid}")
    assert r.status_code == 204
    assert r.content == b""

    assert client.get("/api/todos").json() == []
    assert client.delete(f"/api/todos/{tid}").status_code == 404


def test_notes_api_removed(client):
    assert client.get("/api/notes").status_code == 404
    assert client.post("/api/notes", json={"body": "x"}).status_code == 404


# --- exception handlers -----------------------------------------------------


def test_operational_error_handler_503_generic(client):
    client.app.state.engine = broken_engine()
    client.app.state.session_factory = sessionmaker(
        bind=client.app.state.engine, autoflush=False, autocommit=False
    )
    r = client.get("/api/todos")
    assert r.status_code == 503
    assert r.json() == {"detail": "Service unavailable"}
    assert "database is down" not in r.text


def test_credential_error_handler_503_generic():
    class FailingProvider:
        def get_credentials_with_version(self):
            raise CredentialError("secretsmanager error: AccessDeniedException")

    app = create_app(credential_provider=FailingProvider())
    with TestClient(app) as c:
        r = c.get("/api/todos")
        assert r.status_code == 503
        assert r.json() == {"detail": "Service unavailable"}
        assert "AccessDeniedException" not in r.text


# --- request id middleware --------------------------------------------------


def test_request_id_generated(client):
    r = client.get("/healthz")
    assert "X-Request-ID" in r.headers
    assert len(r.headers["X-Request-ID"]) == 32


def test_request_id_reused(client):
    r = client.get("/healthz", headers={"X-Request-ID": "trace-me-123"})
    assert r.headers["X-Request-ID"] == "trace-me-123"


def test_request_id_regenerated_if_too_long(client):
    r = client.get("/healthz", headers={"X-Request-ID": "x" * 65})
    assert r.headers["X-Request-ID"] != "x" * 65
    assert len(r.headers["X-Request-ID"]) == 32


# --- import / startup behavior ---------------------------------------------


def test_import_backend_app_without_env():
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("DB_SECRET_ARN", None)
    result = subprocess.run(
        [sys.executable, "-c", "import backend.app"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_module_app_startup_without_env_raises(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_SECRET_ARN", raising=False)

    from backend.app import app

    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass
