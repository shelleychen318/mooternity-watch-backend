"""Alert lifecycle operations: acknowledge and resolve.

Transitions:

=============  =================  ==========
From / action  acknowledge        resolve
=============  =================  ==========
active         → acknowledged     → resolved
acknowledged   no-op              → resolved
resolved       InvalidTransition  no-op
=============  =================  ==========

No-ops leave stored timestamps unchanged. Each operation locks the farm row
(the same lock the Alert Engine takes) and then the alert row, so actions
serialize with each other and with event ingestion. Without the farm lock,
ingestion could fold a new event into an alert that is being resolved.
Acknowledging cancels pending check-ins and queues the two-hour warning for the
acknowledging user. Resolving cancels every pending notification for the alert.

Operations flush but never commit; the caller owns the transaction.
"""

from __future__ import annotations

import datetime
import enum
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.alerts.scheduler import cancel_pending, schedule_critical
from app.models import Alert, AlertStatus, Farm, NotificationKind, User

logger = logging.getLogger(__name__)


class AlertNotFound(Exception):
    """The alert does not exist or belongs to another farm."""

    def __init__(self, alert_id: uuid.UUID) -> None:
        super().__init__(f"alert {alert_id} not found")
        self.alert_id = alert_id


class InvalidTransition(Exception):
    """The requested action is not allowed from the alert's current status."""

    def __init__(self, alert_id: uuid.UUID, status: AlertStatus, action: str) -> None:
        super().__init__(f"cannot {action} alert {alert_id} in status {status.value}")
        self.alert_id = alert_id
        self.status = status
        self.action = action


class ResolutionOutcome(enum.StrEnum):
    """Why a producer resolved an alert. Logged only; not persisted."""

    CALF_BORN = "calf_born"
    INCORRECT_LABEL = "incorrect_label"


@dataclass(frozen=True)
class AckResult:
    """The alert after acknowledging, and whether this call made the transition."""

    alert: Alert
    first_ack: bool


def _now(now: datetime.datetime | None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now


def _load_for_update(session: Session, alert_id: uuid.UUID, user: User) -> Alert:
    # Lock order farm -> alert matches handle_calving_event, which avoids
    # deadlocks. FOR NO KEY UPDATE also matches it, since the event insert's FK
    # check holds KEY SHARE on the farm row.
    session.execute(select(Farm.id).where(Farm.id == user.farm_id).with_for_update(key_share=True))
    # Filtering on the user's farm means a cross-farm alert is never locked and
    # raises the same error as a missing one, so callers cannot learn whether
    # another farm's alert exists.
    alert = session.scalar(
        select(Alert).where(Alert.id == alert_id, Alert.farm_id == user.farm_id).with_for_update()
    )
    if alert is None:
        raise AlertNotFound(alert_id)
    return alert


def _log_extra(alert: Alert, user: User) -> dict[str, str]:
    return {
        "alert_id": str(alert.id),
        "farm_id": str(alert.farm_id),
        "user_id": str(user.id),
    }


def acknowledge_alert(
    session: Session,
    alert_id: uuid.UUID,
    user: User,
    *,
    now: datetime.datetime | None = None,
) -> AckResult:
    """Move an ``active`` alert to ``acknowledged``; the alert stays open.

    The first acknowledgement cancels pending check-ins and queues the critical
    warning for ``user``.

    Acknowledging an already-acknowledged alert is a no-op with
    ``first_ack=False``. Raises ``InvalidTransition`` for a resolved alert and
    ``AlertNotFound`` for a missing or cross-farm alert.
    """
    timestamp = _now(now)
    alert = _load_for_update(session, alert_id, user)
    extra = _log_extra(alert, user)

    if alert.status is AlertStatus.RESOLVED:
        logger.info("alert acknowledge rejected", extra={**extra, "status": alert.status.value})
        raise InvalidTransition(alert.id, alert.status, "acknowledge")

    if alert.status is AlertStatus.ACKNOWLEDGED:
        logger.info("alert acknowledge no-op", extra=extra)
        return AckResult(alert=alert, first_ack=False)

    alert.status = AlertStatus.ACKNOWLEDGED
    alert.acknowledged_at = timestamp
    session.flush()
    cancel_pending(session, alert, [NotificationKind.CHECK_IN])
    schedule_critical(session, alert, user, now=timestamp)
    logger.info("alert acknowledged", extra=extra)
    return AckResult(alert=alert, first_ack=True)


def resolve_alert(
    session: Session,
    alert_id: uuid.UUID,
    user: User,
    outcome: ResolutionOutcome,
    *,
    now: datetime.datetime | None = None,
) -> Alert:
    """Move an ``active`` or ``acknowledged`` alert to ``resolved``.

    ``outcome`` is validated and logged but not stored. Resolving an
    already-resolved alert is a no-op. Raises ``AlertNotFound`` for a missing or
    cross-farm alert.
    """
    outcome = ResolutionOutcome(outcome)  # rejects unknown values with ValueError
    timestamp = _now(now)
    alert = _load_for_update(session, alert_id, user)
    extra = _log_extra(alert, user)

    if alert.status is AlertStatus.RESOLVED:
        # The outcome that actually resolved the alert isn't stored; log this
        # call's outcome under a different key so the two aren't confused.
        logger.info("alert resolve no-op", extra={**extra, "requested_outcome": outcome.value})
        return alert

    alert.status = AlertStatus.RESOLVED
    alert.resolved_at = timestamp
    session.flush()
    cancel_pending(session, alert, list(NotificationKind))
    logger.info("alert resolved", extra={**extra, "outcome": outcome.value})
    return alert
