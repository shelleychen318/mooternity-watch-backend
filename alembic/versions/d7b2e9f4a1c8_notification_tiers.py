"""notification tiers

Adds ``kind``/``sequence``/``due_at`` to notifications, the ``cancelled``
status, a unique tier index for idempotent enqueue, and a ``(status, due_at)``
poll index.

Revision ID: d7b2e9f4a1c8
Revises: c4e1a7d2b3f6
Create Date: 2026-12-10 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7b2e9f4a1c8"
down_revision: str | None = "c4e1a7d2b3f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

notification_kind = postgresql.ENUM("initial", "check_in", "critical", name="notification_kind")


def upgrade() -> None:
    # Postgres 12+ allows ADD VALUE inside a transaction; the new value just
    # cannot be used until commit, and this migration does not use it.
    op.execute("ALTER TYPE notification_status ADD VALUE IF NOT EXISTS 'cancelled'")

    notification_kind.create(op.get_bind(), checkfirst=True)
    # Existing rows predate tiers; backfill them as initial notifications.
    op.add_column(
        "notifications",
        sa.Column("kind", notification_kind, nullable=False, server_default="initial"),
    )
    op.alter_column("notifications", "kind", server_default=None)
    op.add_column(
        "notifications",
        sa.Column("sequence", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "notifications",
        sa.Column(
            "due_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_notifications_status_due_at",
        "notifications",
        ["status", "due_at"],
    )
    op.create_index(
        "uq_notifications_tier",
        "notifications",
        ["alert_id", "user_id", "channel", "kind", "sequence"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_notifications_tier", table_name="notifications")
    op.drop_index("ix_notifications_status_due_at", table_name="notifications")
    op.drop_column("notifications", "due_at")
    op.drop_column("notifications", "sequence")
    op.drop_column("notifications", "kind")
    notification_kind.drop(op.get_bind(), checkfirst=True)

    # Postgres cannot drop an enum value; recreate the type without 'cancelled'.
    op.execute("UPDATE notifications SET status = 'failed' WHERE status = 'cancelled'")
    op.execute("ALTER TYPE notification_status RENAME TO notification_status_old")
    op.execute("CREATE TYPE notification_status AS ENUM ('pending', 'sent', 'failed')")
    op.execute(
        "ALTER TABLE notifications ALTER COLUMN status TYPE notification_status "
        "USING status::text::notification_status"
    )
    op.execute("DROP TYPE notification_status_old")
