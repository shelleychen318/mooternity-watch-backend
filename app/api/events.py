"""Event ingestion endpoint.

``POST /v1/events`` validates an event against the versioned schema, persists it
as a single ``events`` row, and dedupes retries by ``event_id``. The event and
any alert handling commit in one transaction.
"""

from __future__ import annotations

import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.alerts.forwarding import AlertForwarder, get_alert_forwarder
from app.api.deps import CurrentDevice, DbSession
from app.models import Device, Event
from app.schemas.classification import HandlingPath, classify
from app.schemas.event import EventPayload
from app.schemas.version import UnsupportedSchemaVersionError, parse_event

router = APIRouter(prefix="/v1/events", tags=["events"])


class CreateEventResponse(BaseModel):
    event_id: str
    received_timestamp: datetime.datetime


def _to_event(payload: EventPayload, device: Device) -> Event:
    """Map the validated wire payload to an ``Event`` ORM row."""
    return Event(
        event_id=payload.event_id,
        farm_id=device.farm_id,
        device_id=device.id,
        event_type=payload.event_type.value,
        confidence=payload.confidence,
        detections=[d.model_dump(mode="json") for d in payload.detections],
        snapshot=payload.snapshot.model_dump(mode="json") if payload.snapshot else None,
        meta=payload.metadata,
        event_timestamp=payload.event_timestamp,
        received_timestamp=datetime.datetime.now(datetime.UTC),
    )


@router.post("", response_model=CreateEventResponse, status_code=201)
def create_event(
    device: CurrentDevice,
    session: DbSession,
    raw: Annotated[Any, Body()],
    forward_alert: Annotated[AlertForwarder, Depends(get_alert_forwarder)],
) -> CreateEventResponse:
    """Validate, persist (idempotently), and acknowledge an edge-device event."""
    try:
        payload = parse_event(raw)
    except UnsupportedSchemaVersionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc

    # One transaction per request: the event insert and the alert handling
    # commit together. If the Alert Engine fails, nothing is persisted, so the
    # device's retry finds no event row and is reprocessed in full.
    event = _to_event(payload, device)
    savepoint = session.begin_nested()
    try:
        session.add(event)
        session.flush()
    except IntegrityError:
        # The expected cause is the ``event_id`` unique constraint — a retried
        # push. Roll back the savepoint and return the originally-stored row so
        # the retry is a no-op success. Any other integrity failure (or a
        # same-id row that is not this device's event) is re-raised.
        savepoint.rollback()
        existing = session.scalar(
            select(Event).where(
                Event.event_id == payload.event_id,
                Event.device_id == device.id,
            )
        )
        if existing is None:
            raise
        return CreateEventResponse(
            event_id=existing.event_id,
            received_timestamp=existing.received_timestamp,
        )

    if classify(payload.event_type) is HandlingPath.ALERT_WORTHY:
        forward_alert(session, event)
    session.commit()

    return CreateEventResponse(
        event_id=event.event_id,
        received_timestamp=event.received_timestamp,
    )
