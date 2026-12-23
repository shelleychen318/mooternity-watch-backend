"""Concurrent calving events for one farm produce exactly one open alert.

Unlike the rest of the API tests, requests here run on separate connections and
really commit, so the farm-row lock is exercised across transactions. The farm
is deleted afterwards (cascading to its devices, events, and alerts).
"""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.alerts.engine import handle_calving_event
from app.alerts.forwarding import get_alert_forwarder
from app.db import get_session
from app.main import create_app
from app.models import Alert, AlertStatus, Device, Event, Farm

DEVICE_KEY = "dev_concurrency_key"


@pytest.fixture
def committed_farm(test_engine: Engine, _schema: None) -> Iterator[Farm]:
    with Session(test_engine, expire_on_commit=False) as session:
        farm = Farm(name="Concurrency Farm")
        session.add(farm)
        session.flush()
        session.add(Device(farm_id=farm.id, device_key=DEVICE_KEY))
        session.commit()
    try:
        yield farm
    finally:
        with Session(test_engine) as session:
            session.delete(session.get(Farm, farm.id))
            session.commit()


def test_concurrent_calving_events_create_one_open_alert(
    test_engine: Engine, committed_farm: Farm
) -> None:
    make_session = sessionmaker(bind=test_engine)

    def _own_session() -> Iterator[Session]:
        session = make_session()
        try:
            yield session
        finally:
            session.close()

    # Both requests insert their event, then meet here before entering the
    # engine, so they contend for the farm lock at the same time.
    barrier = threading.Barrier(2, timeout=10)

    def _synchronized_forwarder(session: Session, event: Event) -> None:
        barrier.wait()
        handle_calving_event(session, event)

    app = create_app()
    app.dependency_overrides[get_session] = _own_session
    app.dependency_overrides[get_alert_forwarder] = lambda: _synchronized_forwarder

    statuses: list[int] = []

    def _post(event_id: str) -> None:
        with TestClient(app) as client:
            resp = client.post(
                "/v1/events",
                json={
                    "event_id": event_id,
                    "schema_version": "1.0",
                    "event_type": "calving_detected",
                    "event_timestamp": "2026-11-25T10:00:00+00:00",
                    "confidence": 0.9,
                    "detections": [],
                    "metadata": {},
                },
                headers={"Authorization": f"Bearer {DEVICE_KEY}"},
            )
            statuses.append(resp.status_code)

    threads = [threading.Thread(target=_post, args=(f"evt_race_{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert statuses == [201, 201]
    with Session(test_engine) as session:
        open_alerts = session.scalar(
            select(func.count())
            .select_from(Alert)
            .where(Alert.farm_id == committed_farm.id, Alert.status != AlertStatus.RESOLVED)
        )
        events = session.scalar(
            select(func.count()).select_from(Event).where(Event.farm_id == committed_farm.id)
        )
    assert events == 2
    assert open_alerts == 1
