"""Add notification_preferences table for outbound Discord/channel filtering.

Revision ID: 0010_t16_alert_prefs
Revises: 0009_t13_incident_event_time
Create Date: 2026-11-21 10:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0010_t16_alert_prefs"
down_revision: str | None = "0009_t13_incident_event_time"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "notification_preferences",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("scope", sa.String(length=32), nullable=False, server_default="all"),
        sa.Column("min_severity", sa.String(length=32), nullable=False, server_default="caution"),
        sa.Column("allowed_domains", json_type, nullable=False, server_default="[]"),
        sa.Column("muted_keywords", json_type, nullable=False, server_default="[]"),
        sa.Column("allow_single_source_high", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_preferences")),
    )


def downgrade() -> None:
    op.drop_table("notification_preferences")
