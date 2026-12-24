"""Alert lifecycle: acknowledge and resolve transitions."""

from __future__ import annotations

import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.alerts.lifecycle import (
    AlertNotFound,
    InvalidTransition,
    ResolutionOutcome,
    acknowledge_alert,
    resolve_alert,
)
from app.models import Alert, AlertStatus, Farm, User
from tests.conftest import make_alert, make_device, make_event, make_farm, make_user

T1 = datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.UTC)
T2 = datetime.datetime(2026, 3, 1, 12, 5, tzinfo=datetime.UTC)
T3 = datetime.datetime(2026, 3, 1, 12, 10, tzinfo=datetime.UTC)


@pytest.fixture
def alert(db_session: Session) -> Alert:
    return make_alert(db_session)


@pytest.fixture
def user(db_session: Session, alert: Alert) -> User:
    return make_user(db_session, farm=db_session.get_one(Farm, alert.farm_id))


def _reload(session: Session, alert_id: uuid.UUID) -> Alert:
    session.expire_all()
    return session.get_one(Alert, alert_id)


# --- acknowledge ------------------------------------------------------------


def test_acknowledge_active(db_session: Session, alert: Alert, user: User) -> None:
    result = acknowledge_alert(db_session, alert.id, user, now=T1)

    assert result.first_ack is True
    assert result.alert.id == alert.id
    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.ACKNOWLEDGED
    assert stored.acknowledged_at == T1
    assert stored.resolved_at is None


def test_acknowledge_twice_is_noop(db_session: Session, alert: Alert, user: User) -> None:
    acknowledge_alert(db_session, alert.id, user, now=T1)
    result = acknowledge_alert(db_session, alert.id, user, now=T2)

    assert result.first_ack is False
    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.ACKNOWLEDGED
    assert stored.acknowledged_at == T1


def test_acknowledge_resolved_is_invalid(db_session: Session, alert: Alert, user: User) -> None:
    resolve_alert(db_session, alert.id, user, ResolutionOutcome.CALF_BORN, now=T1)

    with pytest.raises(InvalidTransition) as exc_info:
        acknowledge_alert(db_session, alert.id, user, now=T2)

    assert exc_info.value.status is AlertStatus.RESOLVED
    assert exc_info.value.action == "acknowledge"
    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.RESOLVED
    assert stored.acknowledged_at is None
    assert stored.resolved_at == T1


# --- resolve ----------------------------------------------------------------


def test_resolve_active(db_session: Session, alert: Alert, user: User) -> None:
    resolved = resolve_alert(db_session, alert.id, user, ResolutionOutcome.CALF_BORN, now=T1)

    assert resolved.id == alert.id
    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.RESOLVED
    assert stored.resolved_at == T1
    assert stored.acknowledged_at is None


def test_resolve_acknowledged_keeps_acknowledged_at(
    db_session: Session, alert: Alert, user: User
) -> None:
    acknowledge_alert(db_session, alert.id, user, now=T1)
    resolve_alert(db_session, alert.id, user, ResolutionOutcome.CALF_BORN, now=T2)

    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.RESOLVED
    assert stored.acknowledged_at == T1
    assert stored.resolved_at == T2


def test_resolve_twice_is_noop(db_session: Session, alert: Alert, user: User) -> None:
    resolve_alert(db_session, alert.id, user, ResolutionOutcome.CALF_BORN, now=T1)
    resolve_alert(db_session, alert.id, user, ResolutionOutcome.INCORRECT_LABEL, now=T3)

    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.RESOLVED
    assert stored.resolved_at == T1


def test_outcomes_persist_identical_state(db_session: Session) -> None:
    farm = make_farm(db_session)
    user = make_user(db_session, farm=farm)
    device = make_device(db_session, farm=farm)
    states = []
    for i, outcome in enumerate(ResolutionOutcome):
        event = make_event(db_session, device=device, event_id=f"evt_{i}")
        alert = make_alert(db_session, event=event)
        acknowledge_alert(db_session, alert.id, user, now=T1)
        resolve_alert(db_session, alert.id, user, outcome, now=T2)
        stored = _reload(db_session, alert.id)
        states.append((stored.status, stored.acknowledged_at, stored.resolved_at))

    assert states == [(AlertStatus.RESOLVED, T1, T2)] * len(ResolutionOutcome)


def test_resolve_rejects_unknown_outcome(db_session: Session, alert: Alert, user: User) -> None:
    with pytest.raises(ValueError):
        resolve_alert(db_session, alert.id, user, "twins")  # type: ignore[arg-type]

    assert _reload(db_session, alert.id).status is AlertStatus.ACTIVE


# --- not found --------------------------------------------------------------


def test_unknown_alert_not_found(db_session: Session, user: User) -> None:
    missing = uuid.uuid4()
    with pytest.raises(AlertNotFound):
        acknowledge_alert(db_session, missing, user, now=T1)
    with pytest.raises(AlertNotFound):
        resolve_alert(db_session, missing, user, ResolutionOutcome.CALF_BORN, now=T1)


def test_cross_farm_user_not_found(db_session: Session, alert: Alert) -> None:
    outsider = make_user(db_session, farm=make_farm(db_session, name="Other"))

    with pytest.raises(AlertNotFound):
        acknowledge_alert(db_session, alert.id, outsider, now=T1)
    with pytest.raises(AlertNotFound):
        resolve_alert(db_session, alert.id, outsider, ResolutionOutcome.CALF_BORN, now=T1)

    stored = _reload(db_session, alert.id)
    assert stored.status is AlertStatus.ACTIVE
    assert stored.acknowledged_at is None
    assert stored.resolved_at is None


def test_naive_now_rejected(db_session: Session, alert: Alert, user: User) -> None:
    naive = datetime.datetime(2026, 3, 1, 12, 0)
    with pytest.raises(ValueError):
        acknowledge_alert(db_session, alert.id, user, now=naive)
    with pytest.raises(ValueError):
        resolve_alert(db_session, alert.id, user, ResolutionOutcome.CALF_BORN, now=naive)

    assert _reload(db_session, alert.id).status is AlertStatus.ACTIVE
