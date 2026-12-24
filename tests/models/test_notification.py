from __future__ import annotations

import datetime

import pytest
from sqlalchemy import Engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Notification, NotificationChannel, NotificationKind, NotificationStatus
from tests.conftest import make_alert, make_user


def test_notification_pending_to_sent(db_session: Session):
    alert = make_alert(db_session)
    user = make_user(db_session)

    notif = Notification(
        alert_id=alert.id,
        user_id=user.id,
        channel=NotificationChannel.SMS,
        kind=NotificationKind.INITIAL,
    )
    db_session.add(notif)
    db_session.flush()
    assert notif.status == NotificationStatus.PENDING
    assert notif.attempts == 0

    notif.status = NotificationStatus.SENT
    notif.sent_at = datetime.datetime.now(datetime.UTC)
    db_session.flush()
    db_session.expire(notif)
    fetched = db_session.get(Notification, notif.id)
    assert fetched.status == NotificationStatus.SENT
    assert fetched.sent_at is not None


def test_notification_pending_to_failed(db_session: Session):
    alert = make_alert(db_session)
    user = make_user(db_session)

    notif = Notification(
        alert_id=alert.id,
        user_id=user.id,
        channel=NotificationChannel.PUSH,
        kind=NotificationKind.INITIAL,
    )
    db_session.add(notif)
    db_session.flush()

    notif.status = NotificationStatus.FAILED
    notif.attempts = 3
    notif.last_error = "provider timeout"
    notif.next_retry_at = datetime.datetime.now(datetime.UTC)
    db_session.flush()
    db_session.expire(notif)
    fetched = db_session.get(Notification, notif.id)
    assert fetched.status == NotificationStatus.FAILED
    assert fetched.attempts == 3
    assert fetched.last_error == "provider timeout"


def test_polling_index_exists(db_session: Session, test_engine: Engine):
    insp = inspect(test_engine)
    indexes = insp.get_indexes("notifications")
    match = [ix for ix in indexes if ix["column_names"] == ["status", "next_retry_at"]]
    assert match, (
        "Expected a composite index on (status, next_retry_at); "
        f"found: {[ix['column_names'] for ix in indexes]}"
    )


def test_due_at_and_sequence_defaults(db_session: Session):
    alert = make_alert(db_session)
    user = make_user(db_session)
    notif = Notification(
        alert_id=alert.id,
        user_id=user.id,
        channel=NotificationChannel.SMS,
        kind=NotificationKind.INITIAL,
    )
    db_session.add(notif)
    db_session.flush()
    db_session.refresh(notif)
    assert notif.sequence == 0
    assert notif.due_at is not None


def test_cancelled_status_accepted(db_session: Session):
    alert = make_alert(db_session)
    user = make_user(db_session)
    notif = Notification(
        alert_id=alert.id,
        user_id=user.id,
        channel=NotificationChannel.SMS,
        kind=NotificationKind.CHECK_IN,
        sequence=1,
        status=NotificationStatus.CANCELLED,
    )
    db_session.add(notif)
    db_session.flush()
    db_session.expire(notif)
    assert db_session.get(Notification, notif.id).status == NotificationStatus.CANCELLED


def test_unique_tier_index_rejects_duplicates(db_session: Session):
    alert = make_alert(db_session)
    user = make_user(db_session)
    for _ in range(2):
        db_session.add(
            Notification(
                alert_id=alert.id,
                user_id=user.id,
                channel=NotificationChannel.SMS,
                kind=NotificationKind.INITIAL,
            )
        )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_due_at_polling_index_exists(db_session: Session, test_engine: Engine):
    indexes = inspect(test_engine).get_indexes("notifications")
    assert any(ix["column_names"] == ["status", "due_at"] for ix in indexes)
