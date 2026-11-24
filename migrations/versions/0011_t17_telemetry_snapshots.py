"""Add telemetry_snapshots time-series table for 24h/48h/7d/30d trend and anomaly analysis.

Revision ID: 0011_t17_telemetry_snapshots
Revises: 0010_t16_alert_prefs
Create Date: 2026-11-23 22:15:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0011_t17_telemetry_snapshots"
down_revision: str | None = "0010_t16_alert_prefs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "telemetry_snapshots",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("scope", sa.String(length=32), nullable=False, server_default="korea_impact"),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("military_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("civilian_count", sa.Integer(), nullable=True),
        sa.Column("gps_low_nacp_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("gps_checked_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("coastal_ais_count", sa.Integer(), nullable=True),
        sa.Column("aisstream_sample_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tanker_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("korea_tanker_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("warship_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("gfw_chn_fishing_hours", sa.Float(), nullable=True),
        sa.Column("gfw_sar_dark_detections", sa.Integer(), nullable=True),
        sa.Column("gfw_presence_cells", sa.Integer(), nullable=True),
        sa.Column("earthquake_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("space_weather_kp", sa.Float(), nullable=True),
        sa.Column("brent_crude", sa.Float(), nullable=True),
        sa.Column("usd_krw", sa.Float(), nullable=True),
        sa.Column("kospi", sa.Float(), nullable=True),
        sa.Column("elevated_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("metrics_json", json_type, nullable=False, server_default="{}"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telemetry_snapshots")),
    )
    op.create_index(
        "ix_telemetry_snapshots_scope_recorded_at",
        "telemetry_snapshots",
        ["scope", "recorded_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_telemetry_snapshots_scope_recorded_at", table_name="telemetry_snapshots")
    op.drop_table("telemetry_snapshots")
