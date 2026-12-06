"""Alert Engine unit tests (M6-T1).

Exercise ``create_alert_for_event`` directly against the test session: an
alert-worthy event produces exactly one ``active`` alert linked to the event.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.alerts.engine import create_alert_for_event
from app.models import Alert, AlertStatus
from tests.conftest import make_event


def _count_alerts(session: Session, event_id) -> int:
    return session.scalar(select(func.count()).select_from(Alert).where(Alert.event_id == event_id))


def test_creates_one_active_alert_linked_to_event(db_session: Session) -> None:
    event = make_event(db_session, event_type="calving_detected")

    alert = create_alert_for_event(db_session, event)

    assert alert.id is not None  # flushed → has a PK
    assert alert.event_id == event.id
    assert alert.farm_id == event.farm_id
    assert alert.status is AlertStatus.ACTIVE
    assert alert.acknowledged_at is None
    assert alert.resolved_at is None
    assert _count_alerts(db_session, event.id) == 1


def test_persists_after_commit(db_session: Session) -> None:
    event = make_event(db_session, event_type="calving_detected")

    created = create_alert_for_event(db_session, event)
    db_session.commit()

    fetched = db_session.get(Alert, created.id)
    assert fetched is not None
    assert fetched.event_id == event.id
