"""Add T04 source records normalization payload and retry queue fields.

Revision ID: 0003_t04_record_normalization
Revises: 0002_t03_source_state_fields
Create Date: 2026-10-31

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003_t04_record_normalization"
down_revision: str | None = "0002_t03_source_state_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Cross-dialect JSON variant matching 0001
JSONVariant = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "source_records",
        sa.Column("normalized_payload", JSONVariant, nullable=True),
    )
    op.add_column(
        "source_records",
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "source_records",
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "source_records",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("source_records") as batch_op:
            batch_op.create_check_constraint(
                "ck_source_records_attempt_count_non_negative",
                "attempt_count >= 0",
            )
    else:
        op.create_check_constraint(
            "ck_source_records_attempt_count_non_negative",
            "source_records",
            "attempt_count >= 0",
        )
    op.create_index(
        "ix_source_records_pending_retry",
        "source_records",
        ["processing_status", "next_retry_at", "locked_until"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_source_records_pending_retry", table_name="source_records")
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("source_records") as batch_op:
            batch_op.drop_constraint(
                "ck_source_records_attempt_count_non_negative",
                type_="check",
            )
            batch_op.drop_column("next_retry_at")
            batch_op.drop_column("last_error")
            batch_op.drop_column("attempt_count")
            batch_op.drop_column("normalized_payload")
        return

    op.drop_constraint(
        "ck_source_records_attempt_count_non_negative",
        "source_records",
        type_="check",
    )
    op.drop_column("source_records", "next_retry_at")
    op.drop_column("source_records", "last_error")
    op.drop_column("source_records", "attempt_count")
    op.drop_column("source_records", "normalized_payload")
