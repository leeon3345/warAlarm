"""Add ix_incidents_event_time index for map query filtering (T13).

Revision ID: 0009_t13_incident_event_time
Revises: 0008_t13_report_kind
Create Date: 2026-11-08 14:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0009_t13_incident_event_time"
down_revision: str | None = "0008_t13_report_kind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_incidents_event_time",
        "incidents",
        ["event_time"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_incidents_event_time", table_name="incidents")
