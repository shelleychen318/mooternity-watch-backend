"""Forwarding seam for alert-worthy events.

The ingestion endpoint calls the forwarder for every event the classifier routes
to the alert-worthy path. The default forwarder delegates to the Alert Engine
(:mod:`app.alerts.engine`).
"""

from __future__ import annotations

import logging
from typing import Protocol

from sqlalchemy.orm import Session

from app.alerts.engine import create_alert_for_event
from app.models import Event

logger = logging.getLogger(__name__)


class AlertForwarder(Protocol):
    """Receives events the classifier routed to the alert-worthy path."""

    def __call__(self, session: Session, event: Event) -> None: ...


def handle_alert_worthy(session: Session, event: Event) -> None:
    """Default forwarder: hand the event to the Alert Engine."""
    create_alert_for_event(session, event)


def get_alert_forwarder() -> AlertForwarder:
    """FastAPI dependency yielding the active alert forwarder."""
    return handle_alert_worthy
