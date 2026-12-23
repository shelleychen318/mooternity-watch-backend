"""Alert Engine: calving events fold into the farm's open alert or create one."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.alerts.engine import handle_calving_event
from app.models import Alert, AlertStatus
from tests.conftest import make_device, make_event, make_farm


def _count_alerts(session: Session, farm_id) -> int:
    return session.scalar(select(func.count()).select_from(Alert).where(Alert.farm_id == farm_id))


def test_no_open_alert_creates_active_alert(db_session: Session) -> None:
    event = make_event(db_session)

    outcome = handle_calving_event(db_session, event)

    assert outcome.created is True
    alert = outcome.alert
    assert alert.id is not None  # flushed → has a PK
    assert alert.event_id == event.id
    assert alert.farm_id == event.farm_id
    assert alert.status is AlertStatus.ACTIVE
    assert alert.acknowledged_at is None
    assert alert.resolved_at is None
    assert _count_alerts(db_session, event.farm_id) == 1


def test_persists_after_commit(db_session: Session) -> None:
    event = make_event(db_session)
    outcome = handle_calving_event(db_session, event)
    db_session.commit()

    fetched = db_session.get(Alert, outcome.alert.id)
    assert fetched is not None
    assert fetched.event_id == event.id


@pytest.mark.parametrize("status", [AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED])
def test_open_alert_absorbs_new_event(db_session: Session, status: AlertStatus) -> None:
    device = make_device(db_session)
    first = make_event(db_session, device=device, event_id="evt_1")
    existing = handle_calving_event(db_session, first).alert
    existing.status = status
    db_session.flush()

    second = make_event(db_session, device=device, event_id="evt_2")
    outcome = handle_calving_event(db_session, second)

    assert outcome.created is False
    assert outcome.alert.id == existing.id
    assert outcome.alert.event_id == first.id  # folded events are not linked
    assert _count_alerts(db_session, device.farm_id) == 1


def test_only_resolved_alert_creates_new_alert(db_session: Session) -> None:
    device = make_device(db_session)
    first = make_event(db_session, device=device, event_id="evt_1")
    old = handle_calving_event(db_session, first).alert
    old.status = AlertStatus.RESOLVED
    db_session.flush()

    second = make_event(db_session, device=device, event_id="evt_2")
    outcome = handle_calving_event(db_session, second)

    assert outcome.created is True
    assert outcome.alert.id != old.id
    assert outcome.alert.status is AlertStatus.ACTIVE
    assert _count_alerts(db_session, device.farm_id) == 2


def test_farms_do_not_share_alerts(db_session: Session) -> None:
    dev_a = make_device(db_session, farm=make_farm(db_session, name="A"), device_key="dev_a")
    dev_b = make_device(db_session, farm=make_farm(db_session, name="B"), device_key="dev_b")

    a = handle_calving_event(db_session, make_event(db_session, device=dev_a, event_id="evt_a"))
    b = handle_calving_event(db_session, make_event(db_session, device=dev_b, event_id="evt_b"))

    assert a.created is True
    assert b.created is True
    assert a.alert.id != b.alert.id
    assert a.alert.farm_id == dev_a.farm_id
    assert b.alert.farm_id == dev_b.farm_id


def test_index_rejects_second_open_alert_for_farm(db_session: Session) -> None:
    device = make_device(db_session)
    first = make_event(db_session, device=device, event_id="evt_1")
    second = make_event(db_session, device=device, event_id="evt_2")
    db_session.add(Alert(farm_id=device.farm_id, event_id=first.id))
    db_session.flush()

    db_session.add(
        Alert(farm_id=device.farm_id, event_id=second.id, status=AlertStatus.ACKNOWLEDGED)
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_index_allows_multiple_resolved_alerts(db_session: Session) -> None:
    device = make_device(db_session)
    for i in range(2):
        event = make_event(db_session, device=device, event_id=f"evt_{i}")
        db_session.add(
            Alert(farm_id=device.farm_id, event_id=event.id, status=AlertStatus.RESOLVED)
        )
    db_session.add(Alert(farm_id=device.farm_id, event_id=event.id))
    db_session.flush()

    assert _count_alerts(db_session, device.farm_id) == 3
