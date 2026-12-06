"""Forwarding seam for alert-worthy events."""

from __future__ import annotations

import logging
from typing import Protocol

from app.models import Event

logger = logging.getLogger(__name__)


class AlertForwarder(Protocol):
    """Receives events the classifier routed to the alert-worthy path."""

    def __call__(self, event: Event) -> None: ...


def handle_alert_worthy(event: Event) -> None:
    """Default forwarder: record that an alert-worthy event was received."""
    logger.info(
        "alert-worthy event received",
        extra={
            "event_id": event.event_id,
            "event_type": event.event_type,
            "farm_id": str(event.farm_id),
        },
    )


def get_alert_forwarder() -> AlertForwarder:
    """FastAPI dependency yielding the active alert forwarder."""
    return handle_alert_worthy
