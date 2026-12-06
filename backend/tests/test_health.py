"""Liveness and readiness while the database is unreachable (Phase 8 E5 drill finding)."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from helpers import check, check_status
from psycopg import OperationalError

from praxis import db
from praxis.settings import get_settings


@contextmanager
def unreachable(*_args, **_kwargs):
    raise OperationalError("connection refused (synthetic)")
    yield  # pragma: no cover


def test_health_and_ready_answer_503_not_500_while_the_database_is_down(client, monkeypatch):
    check_status(client.get("/api/health"), 200)
    monkeypatch.setattr("praxis.api.database", unreachable)
    monkeypatch.setattr("praxis.db.database", unreachable)
    down = client.get("/api/health")
    check_status(down, 503)
    check(down.json() == {"status": "unavailable", "database": False}, "a stated reason, no stack trace")
    not_ready = client.get("/api/ready")
    check_status(not_ready, 503)
    check(not_ready.json() == {"status": "unavailable", "database": False}, "readiness states the same reason")


def test_a_fault_that_is_not_the_database_is_not_reported_as_an_outage(client, monkeypatch):
    """Review fix: a broken build (here, a failing schema lookup) must not read as "database down"."""

    def broken():
        raise RuntimeError("synthetic build fault")

    monkeypatch.setattr("praxis.api.schema_status", broken)
    response = client.get("/api/ready")
    check_status(response, 500)
    check(response.json() == {"detail": "Internal error"}, "the generic error body, not a database outage")


def test_connections_carry_the_configured_connect_timeout(monkeypatch):
    """Review fix: a silent database host fails within the configured timeout, not the driver's 130 s."""
    seen: dict[str, object] = {}

    def fake_connect(*_args, **kwargs):
        seen.update(kwargs)
        raise OperationalError("synthetic: not connecting")

    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    with pytest.raises(OperationalError):
        with db.database():
            pass
    check(seen.get("connect_timeout") == get_settings().db_connect_timeout_seconds, f"connect timeout passed: {seen.get('connect_timeout')}")
