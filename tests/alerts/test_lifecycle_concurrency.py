"""Resolving an alert serializes with event ingestion on the same farm.

Like ``tests/api/test_events_concurrency.py``, this runs on separate connections
that really commit. The farm is deleted afterwards (cascading to its rows).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.alerts.engine import handle_calving_event
from app.alerts.lifecycle import ResolutionOutcome, resolve_alert
from app.models import Alert, AlertStatus, Device, Event, Farm, User


@pytest.fixture
def committed_alert(test_engine: Engine, _schema: None) -> Iterator[Alert]:
    with Session(test_engine, expire_on_commit=False) as session:
        farm = Farm(name="Lifecycle Race Farm")
        session.add(farm)
        session.flush()
        device = Device(farm_id=farm.id, device_key="dev_lifecycle_race")
        session.add_all([device, User(farm_id=farm.id, name="Producer", phone="+15550000001")])
        session.flush()
        event = Event(
            event_id="evt_first",
            farm_id=farm.id,
            device_id=device.id,
            event_type="calving_detected",
        )
        session.add(event)
        session.flush()
        alert = Alert(farm_id=farm.id, event_id=event.id, status=AlertStatus.ACKNOWLEDGED)
        session.add(alert)
        session.commit()
    try:
        yield alert
    finally:
        with Session(test_engine) as session:
            session.delete(session.get(Farm, alert.farm_id))
            session.commit()


def test_event_during_resolve_opens_new_alert(test_engine: Engine, committed_alert: Alert) -> None:
    farm_id = committed_alert.farm_id
    outcomes: list[tuple[bool, object]] = []  # (created, alert id)

    def _ingest() -> None:
        with Session(test_engine) as session:
            device = session.query(Device).filter_by(farm_id=farm_id).one()
            event = Event(
                event_id="evt_second",
                farm_id=farm_id,
                device_id=device.id,
                event_type="calving_detected",
            )
            session.add(event)
            session.flush()
            outcome = handle_calving_event(session, event)
            outcomes.append((outcome.created, outcome.alert.id))
            session.commit()

    with Session(test_engine) as resolver:
        user = resolver.query(User).filter_by(farm_id=farm_id).one()
        resolve_alert(resolver, committed_alert.id, user, ResolutionOutcome.CALF_BORN)

        # Ingestion starts while the resolve is uncommitted. With the farm
        # lock it must wait; without it, it would fold into the old alert.
        ingest = threading.Thread(target=_ingest)
        ingest.start()
        time.sleep(0.5)
        assert ingest.is_alive(), "ingestion did not wait for the resolve's farm lock"
        resolver.commit()

    ingest.join(timeout=10)
    assert not ingest.is_alive()
    assert len(outcomes) == 1
    created, alert_id = outcomes[0]
    assert created is True
    assert alert_id != committed_alert.id
