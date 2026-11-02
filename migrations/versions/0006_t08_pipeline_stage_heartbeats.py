"""Add T08 pipeline stage heartbeats table for cross-process watchdog monitoring.

Revision ID: 0006_t08_stage_heartbeats
Revises: 0005_t06_alert_outbox_fencing
Create Date: 2026-11-02 13:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0006_t08_stage_heartbeats"
down_revision: str | None = "0005_t06_alert_outbox_fencing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pipeline_stage_heartbeats",
        sa.Column("stage", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_status", sa.String(length=32), nullable=False, server_default="healthy"),
        sa.Column("error_code", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("pipeline_stage_heartbeats")
