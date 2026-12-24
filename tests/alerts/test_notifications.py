"""Initial notification enqueue: recipient resolution and engine wiring."""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.alerts import engine as engine_module
from app.alerts.engine import handle_calving_event
from app.alerts.notifications import enqueue, resolve_recipients
from app.models import (
    Farm,
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationPreference,
    NotificationStatus,
)
from tests.conftest import make_alert, make_device, make_event, make_farm, make_user


def _prefs(session: Session, user, **flags) -> None:
    session.add(NotificationPreference(user_id=user.id, **flags))
    session.flush()


def _channels(session: Session, farm_id) -> set[tuple[str, NotificationChannel]]:
    return {(u.name, c) for u, c in resolve_recipients(session, farm_id)}


def test_no_preferences_row_defaults_to_sms(db_session: Session) -> None:
    farm = make_farm(db_session)
    make_user(db_session, farm=farm, name="u", email="u@example.com")
    assert _channels(db_session, farm.id) == {("u", NotificationChannel.SMS)}


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (
            {"sms_enabled": True, "push_enabled": False, "email_enabled": False},
            {NotificationChannel.SMS},
        ),
        (
            {"sms_enabled": False, "push_enabled": False, "email_enabled": True},
            {NotificationChannel.EMAIL},
        ),
        ({"sms_enabled": False, "push_enabled": False, "email_enabled": False}, set()),
        (
            {"sms_enabled": True, "push_enabled": True, "email_enabled": True},
            {NotificationChannel.SMS, NotificationChannel.EMAIL},
        ),
    ],
)
def test_preferences_matrix(db_session: Session, flags, expected) -> None:
    farm = make_farm(db_session)
    user = make_user(db_session, farm=farm, email="u@example.com")
    _prefs(db_session, user, **flags)
    assert {c for _, c in resolve_recipients(db_session, farm.id)} == expected


def test_missing_contact_excluded(db_session: Session) -> None:
    farm = make_farm(db_session)
    user = make_user(db_session, farm=farm, phone=None, email=None)
    _prefs(db_session, user, sms_enabled=True, push_enabled=True, email_enabled=True)
    assert resolve_recipients(db_session, farm.id) == []


def test_push_only_produces_nothing(db_session: Session) -> None:
    farm = make_farm(db_session)
    user = make_user(db_session, farm=farm)
    _prefs(db_session, user, sms_enabled=False, push_enabled=True, email_enabled=False)
    assert resolve_recipients(db_session, farm.id) == []


def test_other_farm_users_excluded(db_session: Session) -> None:
    farm_a = make_farm(db_session, name="A")
    farm_b = make_farm(db_session, name="B")
    make_user(db_session, farm=farm_a, name="a")
    other = make_user(db_session, farm=farm_b, name="b")
    assert _channels(db_session, farm_a.id) == {("a", NotificationChannel.SMS)}
    assert resolve_recipients(db_session, farm_a.id, users=[other]) == []


def test_enqueue_is_idempotent(db_session: Session) -> None:
    alert = make_alert(db_session)
    farm_id = alert.farm_id
    make_user(db_session, farm=db_session.get(Farm, farm_id))
    recipients = resolve_recipients(db_session, farm_id)
    now = datetime.datetime.now(datetime.UTC)
    first = enqueue(db_session, alert, NotificationKind.INITIAL, recipients, due_at=now)
    second = enqueue(db_session, alert, NotificationKind.INITIAL, recipients, due_at=now)
    assert (first, second) == (len(recipients), 0)


def _notifications(session: Session, alert_id) -> list[Notification]:
    return list(session.scalars(select(Notification).where(Notification.alert_id == alert_id)))


def test_new_alert_enqueues_initial_rows(db_session: Session) -> None:
    farm = make_farm(db_session)
    sms_user = make_user(db_session, farm=farm, name="sms")
    both = make_user(db_session, farm=farm, name="both", email="b@example.com")
    _prefs(db_session, both, sms_enabled=True, push_enabled=False, email_enabled=True)
    make_user(db_session, farm=make_farm(db_session, name="other"), name="elsewhere")
    event = make_event(db_session, farm=farm)

    outcome = handle_calving_event(db_session, event)
    db_now = db_session.scalar(select(func.now()))

    rows = _notifications(db_session, outcome.alert.id)
    assert {(r.user_id, r.channel) for r in rows} == {
        (sms_user.id, NotificationChannel.SMS),
        (both.id, NotificationChannel.SMS),
        (both.id, NotificationChannel.EMAIL),
    }
    for r in rows:
        assert r.kind is NotificationKind.INITIAL
        assert r.sequence == 0
        assert r.status is NotificationStatus.PENDING
        assert r.due_at == db_now  # due immediately, on the DB clock


def test_quiet_hours_do_not_block_initial(db_session: Session) -> None:
    farm = make_farm(db_session)
    user = make_user(db_session, farm=farm)
    # A full-day window (00:00-23:59) covers any time of day without wrapping
    # past midnight, so the test doesn't depend on when it runs.
    _prefs(
        db_session,
        user,
        quiet_hours_start=datetime.time(0, 0),
        quiet_hours_end=datetime.time(23, 59, 59),
    )
    outcome = handle_calving_event(db_session, make_event(db_session, farm=farm))
    assert len(_notifications(db_session, outcome.alert.id)) == 1


def test_folded_event_enqueues_nothing(db_session: Session) -> None:
    device = make_device(db_session)
    make_user(db_session, farm=db_session.get(Farm, device.farm_id))
    first = handle_calving_event(
        db_session, make_event(db_session, device=device, event_id="evt_1")
    )
    total_before = db_session.scalar(select(func.count()).select_from(Notification))
    second = handle_calving_event(
        db_session, make_event(db_session, device=device, event_id="evt_2")
    )
    assert second.created is False
    assert db_session.scalar(select(func.count()).select_from(Notification)) == total_before
    assert first.alert.id == second.alert.id


def test_enqueue_failure_raises(db_session: Session, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(engine_module.notifications, "enqueue", boom)
    event = make_event(db_session)
    with pytest.raises(RuntimeError):
        handle_calving_event(db_session, event)
