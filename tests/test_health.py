"""Smoke tests for app import and the /health endpoint."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.config import Environment, Settings
from app.main import _SkipHealthCheckAccessLog, app, create_app

client = TestClient(app)


def test_health_returns_200():
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "version" in body
    # database may be "ok" or "unavailable" depending on whether Postgres is up;
    # the endpoint must stay live either way.
    assert body["database"] in {"ok", "unavailable"}


def test_health_reports_environment_and_stays_live_without_db(monkeypatch):
    """/health stays live and reports the environment when the DB is unreachable.

    An orchestrator must not restart a healthy process over a transient DB outage.
    """
    staging = Settings(environment=Environment.STAGING, auth_secret="a-real-secret")
    monkeypatch.setattr("app.main.get_settings", lambda: staging)
    # Force the DB probe to fail so we exercise the degraded-but-live path.
    monkeypatch.setattr(
        "app.main.check_connection",
        lambda: (_ for _ in ()).throw(RuntimeError("db down")),
    )

    resp = TestClient(create_app()).get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["environment"] == "staging"
    assert body["database"] == "unavailable"


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:1234", "GET", path, "1.1", 200),
        None,
    )


@pytest.mark.parametrize(
    ("path", "kept"),
    [("/health", False), ("/health?probe=1", False), ("/v1/events", True), ("/healthz", True)],
)
def test_access_log_skips_only_health(path: str, kept: bool) -> None:
    """Health probes are dropped from the access log; other requests are kept."""
    assert _SkipHealthCheckAccessLog().filter(_access_record(path)) is kept
