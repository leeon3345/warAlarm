"""Add B'-5 report_kind field to incidents table.

Revision ID: 0008_t13_report_kind
Revises: 0007_t13_map_eligibility
Create Date: 2026-11-08 09:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0008_t13_report_kind"
down_revision: str | None = "0007_t13_map_eligibility"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "incidents",
        sa.Column(
            "report_kind",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'event'"),
        ),
    )


def downgrade() -> None:
    op.drop_column("incidents", "report_kind")
