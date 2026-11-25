"""Add correction_note / corrected_at to incidents (T19 Step 4: correction & false-alarm reports).

Revision ID: 0012_t19_incident_correction
Revises: 0011_t17_telemetry_snapshots
Create Date: 2026-11-24 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0012_t19_incident_correction"
down_revision: str | None = "0011_t17_telemetry_snapshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Both columns are nullable without defaults: a metadata-only change on PostgreSQL (no table rewrite).
    op.add_column("incidents", sa.Column("correction_note", sa.Text(), nullable=True))
    op.add_column("incidents", sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("incidents", "corrected_at")
    op.drop_column("incidents", "correction_note")
