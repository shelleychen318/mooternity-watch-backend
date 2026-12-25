"""Check-in sweep, two-hour critical warning, and cancellation on ack/resolve."""

from __future__ import annotations

import datetime
import logging

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from app.alerts.lifecycle import ResolutionOutcome, acknowledge_alert, resolve_alert
from app.alerts.notifications import enqueue, resolve_recipients
from app.alerts.scheduler import run_schedule_sweep
from app.models import (
    Alert,
    Farm,
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationPreference,
    NotificationStatus,
    User,
)
from tests.conftest import make_alert, make_event, make_farm, make_user

T0 = datetime.datetime(2026, 3, 1, 2, 0, tzinfo=datetime.UTC)


def at(**delta: float) -> datetime.datetime:
    return T0 + datetime.timedelta(**delta)


@pytest.fixture
def alert(db_session: Session) -> Alert:
    farm = make_farm(db_session)
    alert = make_alert(db_session, event=make_event(db_session, farm=farm))
    alert.created_at = T0
    db_session.flush()
    return alert


@pytest.fixture
def users(db_session: Session, alert: Alert) -> tuple[User, User]:
    farm = db_session.get(Farm, alert.farm_id)
    a = make_user(db_session, farm=farm, name="a", phone="+15550000001")
    b = make_user(db_session, farm=farm, name="b", phone="+15550000002", email="b@example.com")
    db_session.add(NotificationPreference(user_id=b.id, sms_enabled=True, email_enabled=True))
    db_session.flush()
    return a, b


def _rows(
    session: Session, alert: Alert, kind: NotificationKind | None = None
) -> list[Notification]:
    stmt = select(Notification).where(Notification.alert_id == alert.id)
    if kind is not None:
        stmt = stmt.where(Notification.kind == kind)
    session.expire_all()
    return list(session.scalars(stmt.order_by(Notification.sequence, Notification.channel)))


def _sequences(session: Session, alert: Alert) -> list[int]:
    return sorted({r.sequence for r in _rows(session, alert, NotificationKind.CHECK_IN)})


# --- Check-in sweep ---------------------------------------------------------


def test_check_in_boundaries(db_session: Session, alert: Alert, users) -> None:
    assert run_schedule_sweep(db_session, now=at(minutes=29, seconds=59)) == 0
    assert _sequences(db_session, alert) == []

    assert run_schedule_sweep(db_session, now=at(minutes=30)) == 3  # a:sms, b:sms, b:email
    assert _sequences(db_session, alert) == [1]

    assert run_schedule_sweep(db_session, now=at(minutes=59, seconds=59)) == 0
    assert run_schedule_sweep(db_session, now=at(minutes=60)) == 3
    assert _sequences(db_session, alert) == [1, 2]


def test_check_in_due_at_and_status(db_session: Session, alert: Alert, users) -> None:
    run_schedule_sweep(db_session, now=at(minutes=45))
    rows = _rows(db_session, alert, NotificationKind.CHECK_IN)
    assert {r.due_at for r in rows} == {at(minutes=30)}
    assert {r.status for r in rows} == {NotificationStatus.PENDING}


def test_repeated_sweep_is_idempotent(db_session: Session, alert: Alert, users) -> None:
    run_schedule_sweep(db_session, now=at(minutes=30))
    assert run_schedule_sweep(db_session, now=at(minutes=30)) == 0
    assert len(_rows(db_session, alert)) == 3


def test_missed_intervals_not_backfilled(db_session: Session, alert: Alert, users) -> None:
    run_schedule_sweep(db_session, now=at(minutes=95))
    assert _sequences(db_session, alert) == [3]


def test_check_ins_stop_at_two_hours(db_session: Session, alert: Alert, users) -> None:
    for minutes in (30, 60, 90, 120, 150, 600):
        run_schedule_sweep(db_session, now=at(minutes=minutes))
    assert _sequences(db_session, alert) == [1, 2, 3]
    assert len(_rows(db_session, alert, NotificationKind.CRITICAL)) == 3


def test_sweep_after_two_hours_sends_only_critical(
    db_session: Session, alert: Alert, users
) -> None:
    run_schedule_sweep(db_session, now=at(hours=5))
    assert _sequences(db_session, alert) == []
    assert len(_rows(db_session, alert, NotificationKind.CRITICAL)) == 3


@pytest.mark.parametrize("action", ["ack", "resolve"])
def test_closed_or_acknowledged_alert_gets_no_check_ins(
    db_session: Session, alert: Alert, users, action: str
) -> None:
    a, _ = users
    if action == "ack":
        acknowledge_alert(db_session, alert.id, a, now=at(minutes=10))
    else:
        resolve_alert(db_session, alert.id, a, ResolutionOutcome.CALF_BORN, now=at(minutes=10))
    run_schedule_sweep(db_session, now=at(hours=3))
    assert _rows(db_session, alert, NotificationKind.CHECK_IN) == []


def test_naive_now_rejected(db_session: Session) -> None:
    with pytest.raises(ValueError):
        run_schedule_sweep(db_session, now=datetime.datetime(2026, 3, 1))


# --- Critical warning -------------------------------------------------------


def test_unacknowledged_alert_warns_all_users_at_two_hours(
    db_session: Session, alert: Alert, users
) -> None:
    run_schedule_sweep(db_session, now=at(hours=1, minutes=59))
    assert _rows(db_session, alert, NotificationKind.CRITICAL) == []

    run_schedule_sweep(db_session, now=at(hours=2))
    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert {(r.user_id, r.channel) for r in rows} == {
        (users[0].id, NotificationChannel.SMS),
        (users[1].id, NotificationChannel.SMS),
        (users[1].id, NotificationChannel.EMAIL),
    }
    assert {r.due_at for r in rows} == {at(hours=2)}

    run_schedule_sweep(db_session, now=at(hours=2, minutes=30))
    assert len(_rows(db_session, alert, NotificationKind.CRITICAL)) == 3


def test_ack_before_two_hours_schedules_for_acknowledger_only(
    db_session: Session, alert: Alert, users
) -> None:
    _, b = users
    acknowledge_alert(db_session, alert.id, b, now=at(minutes=10))
    run_schedule_sweep(db_session, now=at(hours=3))

    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert {(r.user_id, r.channel) for r in rows} == {
        (b.id, NotificationChannel.SMS),
        (b.id, NotificationChannel.EMAIL),
    }
    assert {r.due_at for r in rows} == {at(hours=2)}


def test_ack_after_two_hours_is_due_immediately(db_session: Session, alert: Alert, users) -> None:
    a, _ = users
    acknowledge_alert(db_session, alert.id, a, now=at(hours=2, minutes=30))
    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert [(r.user_id, r.due_at) for r in rows] == [(a.id, at(hours=2, minutes=30))]


def test_repeated_ack_changes_nothing(db_session: Session, alert: Alert, users) -> None:
    a, b = users
    acknowledge_alert(db_session, alert.id, a, now=at(minutes=10))
    acknowledge_alert(db_session, alert.id, b, now=at(minutes=20))
    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert [(r.user_id, r.channel) for r in rows] == [(a.id, NotificationChannel.SMS)]


def test_ack_with_no_deliverable_channel_logs_warning(
    db_session: Session, alert: Alert, caplog: pytest.LogCaptureFixture
) -> None:
    user = make_user(db_session, farm=db_session.get(Farm, alert.farm_id), phone=None)
    with caplog.at_level(logging.WARNING, logger="app.alerts.scheduler"):
        acknowledge_alert(db_session, alert.id, user, now=at(minutes=10))
    assert _rows(db_session, alert, NotificationKind.CRITICAL) == []
    assert "critical warning has no deliverable channel" in caplog.messages


# --- Cancellation -----------------------------------------------------------


def test_ack_cancels_pending_check_ins_only(db_session: Session, alert: Alert, users) -> None:
    a, _ = users
    recipients = resolve_recipients(db_session, alert.farm_id, users=[a])
    enqueue(db_session, alert, NotificationKind.INITIAL, recipients)
    run_schedule_sweep(db_session, now=at(minutes=30))
    sent = _rows(db_session, alert, NotificationKind.CHECK_IN)[0]
    sent.status = NotificationStatus.SENT
    db_session.flush()

    acknowledge_alert(db_session, alert.id, a, now=at(minutes=40))

    statuses = {(r.kind, r.id == sent.id, r.status) for r in _rows(db_session, alert)}
    assert (NotificationKind.INITIAL, False, NotificationStatus.PENDING) in statuses
    assert (NotificationKind.CHECK_IN, True, NotificationStatus.SENT) in statuses
    assert (NotificationKind.CHECK_IN, False, NotificationStatus.CANCELLED) in statuses
    assert (NotificationKind.CRITICAL, False, NotificationStatus.PENDING) in statuses


def test_resolve_cancels_all_pending(db_session: Session, alert: Alert, users) -> None:
    a, _ = users
    enqueue(
        db_session, alert, NotificationKind.INITIAL, resolve_recipients(db_session, alert.farm_id)
    )
    run_schedule_sweep(db_session, now=at(minutes=30))
    acknowledge_alert(db_session, alert.id, a, now=at(minutes=40))

    resolve_alert(db_session, alert.id, a, ResolutionOutcome.INCORRECT_LABEL, now=at(minutes=50))

    rows = _rows(db_session, alert)
    assert {r.kind for r in rows} == set(NotificationKind)
    assert {r.status for r in rows} == {NotificationStatus.CANCELLED}

    run_schedule_sweep(db_session, now=at(hours=3))
    assert len(_rows(db_session, alert)) == len(rows)


def test_ack_after_sweep_critical_cancels_other_users(
    db_session: Session, alert: Alert, users
) -> None:
    a, b = users
    run_schedule_sweep(db_session, now=at(hours=2))
    acknowledge_alert(db_session, alert.id, b, now=at(hours=2, minutes=5))

    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert {(r.user_id, r.status) for r in rows} == {
        (a.id, NotificationStatus.CANCELLED),
        (b.id, NotificationStatus.PENDING),
    }


def test_ack_without_channel_keeps_others_critical(
    db_session: Session, alert: Alert, users
) -> None:
    run_schedule_sweep(db_session, now=at(hours=2))
    no_channel = make_user(db_session, farm=db_session.get(Farm, alert.farm_id), phone=None)
    acknowledge_alert(db_session, alert.id, no_channel, now=at(hours=2, minutes=5))

    rows = _rows(db_session, alert, NotificationKind.CRITICAL)
    assert len(rows) == 3
    assert {r.status for r in rows} == {NotificationStatus.PENDING}


# --- Sweep edge cases -------------------------------------------------------


def test_sweep_skips_stale_alerts(db_session: Session, alert: Alert, users) -> None:
    assert run_schedule_sweep(db_session, now=at(hours=6, minutes=1)) == 0
    assert _rows(db_session, alert) == []


def test_sweep_with_no_deliverable_users(db_session: Session, alert: Alert) -> None:
    make_user(db_session, farm=db_session.get(Farm, alert.farm_id), phone=None)
    assert run_schedule_sweep(db_session, now=at(minutes=30)) == 0
    assert run_schedule_sweep(db_session, now=at(hours=2)) == 0
    assert _rows(db_session, alert) == []


def test_sweep_skips_locked_alert(test_engine: Engine, _schema: None) -> None:
    # Needs committed rows so a second connection can see and lock them.
    with Session(test_engine) as setup:
        farm = make_farm(setup, name="Lock Farm")
        alert = make_alert(setup, event=make_event(setup, farm=farm, event_id="evt_lock"))
        make_user(setup, farm=farm)
        alert.created_at = T0
        setup.commit()
        alert_id, farm_id = alert.id, farm.id

    try:
        with test_engine.connect() as locker, locker.begin():
            locker.execute(select(Alert.id).where(Alert.id == alert_id).with_for_update())
            with Session(test_engine) as sweeper:
                assert run_schedule_sweep(sweeper, now=at(minutes=30)) == 0
                sweeper.rollback()

        with Session(test_engine) as sweeper:
            assert run_schedule_sweep(sweeper, now=at(minutes=30)) == 1
            sweeper.rollback()
    finally:
        with Session(test_engine) as cleanup:
            cleanup.execute(delete(Alert).where(Alert.id == alert_id))
            cleanup.execute(delete(Farm).where(Farm.id == farm_id))
            cleanup.commit()
