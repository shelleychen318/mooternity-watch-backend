"""Alert lifecycle operations: acknowledge and resolve.

Transitions:

=============  =================  ==========
From / action  acknowledge        resolve
=============  =================  ==========
active         → acknowledged     → resolved
acknowledged   no-op              → resolved
resolved       InvalidTransition  no-op
=============  =================  ==========

No-ops leave stored timestamps unchanged. Each operation locks the alert row so
concurrent actions serialize. Operations flush but never commit; the caller owns
the transaction.
"""

from __future__ import annotations

import datetime
import enum
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Alert, AlertStatus, User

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
    return now if now is not None else datetime.datetime.now(datetime.UTC)


def _load_for_update(session: Session, alert_id: uuid.UUID, user: User) -> Alert:
    alert = session.scalar(select(Alert).where(Alert.id == alert_id).with_for_update())
    # A cross-farm alert raises the same error as a missing one, so callers
    # cannot learn whether another farm's alert exists.
    if alert is None or alert.farm_id != user.farm_id:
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

    Acknowledging an already-acknowledged alert is a no-op with
    ``first_ack=False``. Raises ``InvalidTransition`` for a resolved alert and
    ``AlertNotFound`` for a missing or cross-farm alert.
    """
    alert = _load_for_update(session, alert_id, user)
    extra = _log_extra(alert, user)

    if alert.status is AlertStatus.RESOLVED:
        logger.info("alert acknowledge rejected", extra={**extra, "status": alert.status.value})
        raise InvalidTransition(alert.id, alert.status, "acknowledge")

    if alert.status is AlertStatus.ACKNOWLEDGED:
        logger.info("alert acknowledge no-op", extra=extra)
        return AckResult(alert=alert, first_ack=False)

    alert.status = AlertStatus.ACKNOWLEDGED
    alert.acknowledged_at = _now(now)
    session.flush()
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
    alert = _load_for_update(session, alert_id, user)
    extra = {**_log_extra(alert, user), "outcome": outcome.value}

    if alert.status is AlertStatus.RESOLVED:
        logger.info("alert resolve no-op", extra=extra)
        return alert

    alert.status = AlertStatus.RESOLVED
    alert.resolved_at = _now(now)
    session.flush()
    logger.info("alert resolved", extra=extra)
    return alert
