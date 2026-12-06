"""The Alert Engine.

Turns an alert-worthy event into a persisted alert and enqueues the notification
work.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.models import Alert, Event

logger = logging.getLogger(__name__)


def create_alert_for_event(session: Session, event: Event) -> Alert:
    """Create one ``active`` alert for an alert-worthy event and return it."""
    alert = Alert(farm_id=event.farm_id, event_id=event.id)
    session.add(alert)
    session.flush()  # assign alert.id without committing

    logger.info(
        "alert created",
        extra={
            "alert_id": str(alert.id),
            "event_id": event.event_id,
            "farm_id": str(event.farm_id),
        },
    )
    return alert
