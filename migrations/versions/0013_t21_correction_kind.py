"""Add correction_kind to incidents (T21 Step 0: alert-text correction vs. incident denial).

Revision ID: 0013_t21_correction_kind
Revises: 0012_t19_incident_correction
Create Date: 2026-11-26 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0013_t21_correction_kind"
down_revision: str | None = "0012_t19_incident_correction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable, no default: metadata-only on PostgreSQL. NULL on a corrected row keeps the legacy
    # "suppress further alerts" meaning, so no backfill is needed.
    op.add_column("incidents", sa.Column("correction_kind", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("incidents", "correction_kind")
