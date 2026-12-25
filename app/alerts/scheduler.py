"""Follow-up notification schedule: 30-minute check-ins and the two-hour warning.

Schedule, measured from the alert's persisted ``created_at``:

- While the alert is ``active``, check-in ``n`` (n >= 1) is due at
  ``created_at + n * CHECK_IN_INTERVAL`` for every eligible farm recipient.
  Check-ins stop before ``CRITICAL_AFTER`` (30, 60 and 90 minutes): the
  critical warning replaces the check-in that would fall at two hours, and
  nothing repeats after it.
- At ``CRITICAL_AFTER``, the critical warning goes to every eligible farm
  recipient if the alert is still ``active``. If someone acknowledged it first,
  the warning goes to the acknowledging user only (see ``schedule_critical``).
- Resolution cancels pending rows and stops both tiers.
- Alerts older than ``STALE_AFTER`` are skipped and logged. Without the cutoff, the
  first sweep after a deploy or a long outage would send critical warnings for
  alerts that were left open days ago.

Only the current check-in is enqueued. Intervals missed while no sweep ran are
not backfilled, so a restart produces one check-in instead of a burst. Like initial
notifications, check-ins and critical warnings ignore quiet hours.

The unique tier index on ``notifications`` makes every enqueue idempotent, so
repeated sweeps, restarts and concurrent workers cannot queue a tier twice.
Nothing here commits; the caller owns the transaction.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.alerts.notifications import enqueue, resolve_recipients
from app.models import (
    Alert,
    AlertStatus,
    Notification,
    NotificationKind,
    NotificationStatus,
    User,
)

logger = logging.getLogger(__name__)

CHECK_IN_INTERVAL = datetime.timedelta(minutes=30)
CRITICAL_AFTER = datetime.timedelta(hours=2)
# Stage II calving rarely runs past a few hours, so a warning after this is noise.
# The margin past CRITICAL_AFTER still covers a worker outage of a few hours.
STALE_AFTER = datetime.timedelta(hours=6)


def check_in_sequence(alert: Alert, now: datetime.datetime) -> int:
    """The latest check-in number due at ``now``; 0 means none is due yet."""
    return max(0, (now - alert.created_at) // CHECK_IN_INTERVAL)


def run_schedule_sweep(session: Session, *, now: datetime.datetime) -> int:
    """Enqueue due check-ins and unacknowledged critical warnings; return rows added.

    Active alerts are read ``FOR SHARE SKIP LOCKED``. An alert being acknowledged
    or resolved holds its row lock, so the sweep skips it this round instead of
    queueing a row the lifecycle change is about to make stale.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    alerts = session.scalars(
        select(Alert)
        .where(
            Alert.status == AlertStatus.ACTIVE,
            Alert.created_at <= now - CHECK_IN_INTERVAL,
        )
        .order_by(Alert.created_at)
        .with_for_update(read=True, skip_locked=True)
    ).all()

    inserted = 0
    for alert in alerts:
        if now - alert.created_at > STALE_AFTER:
            logger.info(
                "stale alert skipped by schedule sweep",
                extra={"alert_id": str(alert.id), "created_at": alert.created_at.isoformat()},
            )
            continue
        recipients = resolve_recipients(session, alert.farm_id)
        n = check_in_sequence(alert, now)
        if n * CHECK_IN_INTERVAL < CRITICAL_AFTER:
            inserted += enqueue(
                session,
                alert,
                NotificationKind.CHECK_IN,
                recipients,
                sequence=n,
                due_at=alert.created_at + n * CHECK_IN_INTERVAL,
            )
        else:
            inserted += enqueue(
                session,
                alert,
                NotificationKind.CRITICAL,
                recipients,
                due_at=alert.created_at + CRITICAL_AFTER,
            )
    return inserted


def schedule_critical(session: Session, alert: Alert, user: User, *, now: datetime.datetime) -> int:
    """Queue the two-hour warning for the acknowledging user; return rows added.

    Due at ``created_at + CRITICAL_AFTER``, or ``now`` if that has passed. Pending
    critical rows for other users, queued by a sweep before the acknowledgement,
    are cancelled, unless ``user`` has no deliverable channel, in which case they
    stay queued so someone still gets the warning. Call on first acknowledgement
    only, under the alert row lock.
    """
    recipients = resolve_recipients(session, alert.farm_id, users=[user])
    if not recipients:
        logger.warning(
            "critical warning has no deliverable channel",
            extra={"alert_id": str(alert.id), "user_id": str(user.id)},
        )
        return 0
    cancel_pending(session, alert, [NotificationKind.CRITICAL], exclude_user=user)
    return enqueue(
        session,
        alert,
        NotificationKind.CRITICAL,
        recipients,
        due_at=max(alert.created_at + CRITICAL_AFTER, now),
    )


def cancel_pending(
    session: Session,
    alert: Alert,
    kinds: Iterable[NotificationKind],
    *,
    exclude_user: User | None = None,
) -> int:
    """Mark the alert's ``pending`` rows of ``kinds`` as ``cancelled``; return the count.

    Rows for ``exclude_user`` are left alone.
    """
    kinds = list(kinds)
    conditions = [
        Notification.alert_id == alert.id,
        Notification.status == NotificationStatus.PENDING,
        Notification.kind.in_(kinds),
    ]
    if exclude_user is not None:
        conditions.append(Notification.user_id != exclude_user.id)
    result = session.execute(
        update(Notification)
        .where(*conditions)
        .values(status=NotificationStatus.CANCELLED)
        .execution_options(synchronize_session="fetch")
    )
    count = result.rowcount
    if count:
        logger.info(
            "notifications cancelled",
            extra={
                "alert_id": str(alert.id),
                "kinds": [k.value for k in kinds],
                "count": count,
            },
        )
    return count
