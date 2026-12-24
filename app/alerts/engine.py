"""The Alert Engine.

Turns an alert-worthy event into a persisted alert. Repeat events on a farm fold
into that farm's open (``active`` or ``acknowledged``) alert; a new alert is
created only when the farm has none open. Status changes after creation live in
``app.alerts.lifecycle``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Alert, AlertStatus, Event, Farm

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AlertOutcome:
    """The farm's open alert after handling an event, and whether it is new."""

    alert: Alert
    created: bool


def handle_calving_event(session: Session, event: Event) -> AlertOutcome:
    """Fold ``event`` into its farm's open alert, or create a new ``active`` one.

    Does not commit; the caller owns the transaction.
    """
    session.execute(select(Farm.id).where(Farm.id == event.farm_id).with_for_update(key_share=True))

    open_alert = session.scalar(
        select(Alert).where(
            Alert.farm_id == event.farm_id,
            Alert.status != AlertStatus.RESOLVED,
        )
    )
    log_extra = {"event_id": event.event_id, "farm_id": str(event.farm_id)}

    if open_alert is not None:
        logger.info("alert folded", extra={**log_extra, "alert_id": str(open_alert.id)})
        return AlertOutcome(alert=open_alert, created=False)

    alert = Alert(farm_id=event.farm_id, event_id=event.id, status=AlertStatus.ACTIVE)
    session.add(alert)
    session.flush()  # assign alert.id without committing
    logger.info("alert created", extra={**log_extra, "alert_id": str(alert.id)})
    return AlertOutcome(alert=alert, created=True)
