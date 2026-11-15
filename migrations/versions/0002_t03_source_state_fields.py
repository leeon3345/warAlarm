"""Add T03 source state tracking and concurrency fields.

Revision ID: 0002_t03_source_state_fields
Revises: 0001_initial_schema
Create Date: 2026-10-30

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0002_t03_source_state_fields"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "source_state",
        sa.Column(
            "consecutive_empty_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "source_state",
        sa.Column("last_non_empty_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "source_state",
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "source_state",
        sa.Column("next_poll_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_source_state_next_poll_claim",
        "source_state",
        ["next_poll_at", "locked_until", "health_status"],
        unique=False,
    )
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("source_state") as batch_op:
            batch_op.create_check_constraint(
                "ck_source_state_consecutive_empty_count_non_negative",
                "consecutive_empty_count >= 0",
            )
    else:
        op.create_check_constraint(
            "ck_source_state_consecutive_empty_count_non_negative",
            "source_state",
            "consecutive_empty_count >= 0",
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        op.drop_index("ix_source_state_next_poll_claim", table_name="source_state")
        with op.batch_alter_table("source_state") as batch_op:
            batch_op.drop_constraint(
                "ck_source_state_consecutive_empty_count_non_negative",
                type_="check",
            )
            batch_op.drop_column("next_poll_at")
            batch_op.drop_column("locked_until")
            batch_op.drop_column("last_non_empty_at")
            batch_op.drop_column("consecutive_empty_count")
        return

    op.drop_constraint(
        "ck_source_state_consecutive_empty_count_non_negative",
        "source_state",
        type_="check",
    )
    op.drop_index("ix_source_state_next_poll_claim", table_name="source_state")
    op.drop_column("source_state", "next_poll_at")
    op.drop_column("source_state", "locked_until")
    op.drop_column("source_state", "last_non_empty_at")
    op.drop_column("source_state", "consecutive_empty_count")
