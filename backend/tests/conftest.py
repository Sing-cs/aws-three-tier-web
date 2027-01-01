"""Pytest fixtures."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.models import Base


@pytest.fixture
def client():
    app = create_app(database_url="sqlite://")
    with TestClient(app) as c:
        Base.metadata.create_all(app.state.engine)
        yield c
