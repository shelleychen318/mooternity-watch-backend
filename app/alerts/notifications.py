"""Queue ``pending`` notification rows for an alert; nothing is sent here.

Initial notifications ignore quiet hours, so these helpers do not read them.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import (
    Alert,
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationPreference,
    NotificationStatus,
    User,
)

logger = logging.getLogger(__name__)

Recipient = tuple[User, NotificationChannel]


@dataclass(frozen=True)
class ChannelFlags:
    sms: bool
    push: bool
    email: bool


# Used when a user has no preferences row. Mirrors the model defaults.
DEFAULT_FLAGS = ChannelFlags(sms=True, push=True, email=False)


def channel_flags(pref: NotificationPreference | None) -> ChannelFlags:
    """The user's enabled channels, falling back to the defaults without a row."""
    if pref is None:
        return DEFAULT_FLAGS
    return ChannelFlags(sms=pref.sms_enabled, push=pref.push_enabled, email=pref.email_enabled)


def resolve_recipients(
    session: Session,
    farm_id: uuid.UUID,
    *,
    users: Iterable[User] | None = None,
) -> list[Recipient]:
    """Return ``(user, channel)`` pairs for each enabled, deliverable channel.

    ``users`` narrows the set; users on other farms are dropped. SMS needs a
    phone, email needs an email, and push is not enqueued.
    """
    if users is None:
        candidates = list(
            session.scalars(select(User).where(User.farm_id == farm_id).order_by(User.id))
        )
    else:
        candidates = [u for u in users if u.farm_id == farm_id]
    if not candidates:
        return []

    prefs = {
        p.user_id: p
        for p in session.scalars(
            select(NotificationPreference).where(
                NotificationPreference.user_id.in_([u.id for u in candidates])
            )
        )
    }

    recipients: list[Recipient] = []
    for user in candidates:
        flags = channel_flags(prefs.get(user.id))
        if flags.sms and user.phone:
            recipients.append((user, NotificationChannel.SMS))
        if flags.email and user.email:
            recipients.append((user, NotificationChannel.EMAIL))
    return recipients


def enqueue(
    session: Session,
    alert: Alert,
    kind: NotificationKind,
    recipients: Sequence[Recipient],
    *,
    sequence: int = 0,
    due_at: datetime.datetime | None = None,
) -> int:
    """Insert a ``pending`` row per recipient, skipping existing ones; return the count.

    ``due_at`` defaults to the database's ``now()``, the clock the worker polls
    against. Does not commit.
    """
    if not recipients:
        return 0
    rows = [
        {
            "alert_id": alert.id,
            "user_id": user.id,
            "channel": channel,
            "status": NotificationStatus.PENDING,
            "kind": kind,
            "sequence": sequence,
            "attempts": 0,
            **({"due_at": due_at} if due_at is not None else {}),
        }
        for user, channel in recipients
    ]
    stmt = (
        insert(Notification)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=["alert_id", "user_id", "channel", "kind", "sequence"]
        )
        .returning(Notification.id)
    )
    inserted = len(session.execute(stmt).all())
    logger.info(
        "notifications enqueued",
        extra={
            "alert_id": str(alert.id),
            "kind": kind.value,
            "sequence": sequence,
            "count": inserted,
        },
    )
    return inserted
