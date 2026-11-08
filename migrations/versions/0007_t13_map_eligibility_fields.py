"""Add B-3 crisis map eligibility gate fields to incidents table.

Revision ID: 0007_t13_map_eligibility
Revises: 0006_t08_stage_heartbeats
Create Date: 2026-11-07 13:15:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0007_t13_map_eligibility"
down_revision: str | None = "0006_t08_stage_heartbeats"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "incidents",
        sa.Column(
            "map_eligible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "incidents",
        sa.Column(
            "map_exclusion_reason",
            sa.String(length=64),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("incidents", "map_exclusion_reason")
    op.drop_column("incidents", "map_eligible")
