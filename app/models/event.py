"""Event model: one row per event pushed by an edge device.

The device-generated ``event_id`` is unique, so a retried push cannot create a
duplicate row. ``event_type`` is a plain string; validation lives in the payload
schema. ``received_timestamp`` is set server-side because device clocks are not
trusted for ordering.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import DateTime, Float, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKey


class Event(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "events"

    event_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    farm_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("farms.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    detections: Mapped[list | dict | None] = mapped_column(JSONB, nullable=True)
    snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # ``metadata`` is reserved on the declarative base, so the attribute is ``meta``.
    meta: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)

    event_timestamp: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    received_timestamp: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
