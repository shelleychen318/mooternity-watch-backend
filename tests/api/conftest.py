"""A TestClient wired to the test database's transaction.

Handlers commit, so the session joins the fixture's outer transaction via a
SAVEPOINT that restarts on each commit (SQLAlchemy's "join an external
transaction" recipe), keeping per-test isolation.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.alerts.forwarding import get_alert_forwarder
from app.db import get_session
from app.main import create_app
from app.models import Event


class ForwarderSpy:
    """Records events handed to the alert-forwarding seam."""

    def __init__(self) -> None:
        self.calls: list[tuple[Session, Event]] = []

    def __call__(self, session: Session, event: Event) -> None:
        self.calls.append((session, event))


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    """TestClient whose ``get_session`` yields the test's transaction session.

    Via ``db_session``, skips when no test database is reachable.
    """
    db_session.connection().begin_nested()

    @event.listens_for(db_session, "after_transaction_end")
    def _restart_savepoint(session: Session, transaction) -> None:
        if transaction.nested and not transaction._parent.nested:
            session.begin_nested()

    def _override_get_session() -> Iterator[Session]:
        try:
            yield db_session
        except Exception:
            # Mirror ``get_session``'s close(): a failed request's work is
            # discarded, never left pending for a later commit.
            db_session.rollback()
            raise

    app = create_app()
    app.dependency_overrides[get_session] = _override_get_session

    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        event.remove(db_session, "after_transaction_end", _restart_savepoint)
        app.dependency_overrides.clear()


@pytest.fixture
def forwarder_spy(client: TestClient) -> ForwarderSpy:
    """Override the alert-forwarding seam with a spy that records its calls."""
    spy = ForwarderSpy()
    client.app.dependency_overrides[get_alert_forwarder] = lambda: spy
    return spy
