"""ORM models. Importing this package registers every table on ``Base.metadata``."""

from __future__ import annotations

from app.db import Base
from app.models.alert import Alert, AlertStatus
from app.models.base import TimestampMixin, UUIDPrimaryKey
from app.models.device import Device
from app.models.event import Event
from app.models.farm import Farm
from app.models.notification import (
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationStatus,
)
from app.models.notification_preference import NotificationPreference
from app.models.user import User

__all__ = [
    "Alert",
    "AlertStatus",
    "Base",
    "Device",
    "Event",
    "Farm",
    "Notification",
    "NotificationChannel",
    "NotificationKind",
    "NotificationPreference",
    "NotificationStatus",
    "TimestampMixin",
    "UUIDPrimaryKey",
    "User",
]
