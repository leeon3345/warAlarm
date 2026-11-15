"""Add T05 incident linking queue, fencing token, and state fields.

Revision ID: 0004_t05_incident_linking_state
Revises: 0003_t04_record_normalization
Create Date: 2026-10-31

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004_t05_incident_linking_state"
down_revision: str | None = "0003_t04_record_normalization"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Add T05 linking persistent queue and fencing columns
    op.add_column(
        "source_records",
        sa.Column(
            "claim_generation",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "source_records",
        sa.Column(
            "link_status",
            sa.String(length=64),
            nullable=False,
            server_default="pending",
        ),
    )
    op.add_column(
        "source_records",
        sa.Column(
            "link_attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "source_records",
        sa.Column("link_locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "source_records",
        sa.Column("link_next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "source_records",
        sa.Column("link_last_error", sa.Text(), nullable=True),
    )

    # 2. Add non-negative check constraints (batch rebuild required only on SQLite)
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("source_records") as batch_op:
            batch_op.create_check_constraint(
                "ck_source_records_claim_generation_non_negative",
                "claim_generation >= 0",
            )
            batch_op.create_check_constraint(
                "ck_source_records_link_attempt_count_non_negative",
                "link_attempt_count >= 0",
            )
    else:
        op.create_check_constraint(
            "ck_source_records_claim_generation_non_negative",
            "source_records",
            "claim_generation >= 0",
        )
        op.create_check_constraint(
            "ck_source_records_link_attempt_count_non_negative",
            "source_records",
            "link_attempt_count >= 0",
        )

    # 3. Add linking queue index
    op.create_index(
        "ix_source_records_link_queue",
        "source_records",
        ["link_status", "link_next_retry_at", "link_locked_until"],
        unique=False,
    )

    # 4. Backfill existing linked records:
    # If a source_record is already referenced in incident_sources, set link_status = 'linked'
    op.execute(
        """
        UPDATE source_records
        SET link_status = 'linked'
        WHERE id IN (SELECT source_record_id FROM incident_sources);
        """
    )


def downgrade() -> None:
    op.drop_index("ix_source_records_link_queue", table_name="source_records")
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("source_records") as batch_op:
            batch_op.drop_constraint(
                "ck_source_records_link_attempt_count_non_negative",
                type_="check",
            )
            batch_op.drop_constraint(
                "ck_source_records_claim_generation_non_negative",
                type_="check",
            )
            batch_op.drop_column("link_last_error")
            batch_op.drop_column("link_next_retry_at")
            batch_op.drop_column("link_locked_until")
            batch_op.drop_column("link_attempt_count")
            batch_op.drop_column("link_status")
            batch_op.drop_column("claim_generation")
        return

    op.drop_constraint(
        "ck_source_records_link_attempt_count_non_negative",
        "source_records",
        type_="check",
    )
    op.drop_constraint(
        "ck_source_records_claim_generation_non_negative",
        "source_records",
        type_="check",
    )
    op.drop_column("source_records", "link_last_error")
    op.drop_column("source_records", "link_next_retry_at")
    op.drop_column("source_records", "link_locked_until")
    op.drop_column("source_records", "link_attempt_count")
    op.drop_column("source_records", "link_status")
    op.drop_column("source_records", "claim_generation")
