"""one open alert per farm

Revision ID: c4e1a7d2b3f6
Revises: 9dac9a91b0d9
Create Date: 2026-12-08 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e1a7d2b3f6"
down_revision: str | None = "9dac9a91b0d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_alerts_one_open_per_farm",
        "alerts",
        ["farm_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'resolved'"),
    )


def downgrade() -> None:
    op.drop_index("uq_alerts_one_open_per_farm", table_name="alerts")
