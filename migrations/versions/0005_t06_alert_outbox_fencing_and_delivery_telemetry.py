"""Add T06 alert_outbox fencing token and alert_deliveries telemetry fields.

Revision ID: 0005_t06_alert_outbox_fencing
Revises: 0004_t05_incident_linking_state
Create Date: 2026-11-01

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic (<= 32 chars for alembic_version.version_num).
revision: str = "0005_t06_alert_outbox_fencing"
down_revision: str | None = "0004_t05_incident_linking_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    is_sqlite = op.get_context().dialect.name == "sqlite"

    # 1. Add monotonic claim_generation fencing token to alert_outbox
    op.add_column(
        "alert_outbox",
        sa.Column(
            "claim_generation",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )
    if is_sqlite:
        with op.batch_alter_table("alert_outbox") as batch_op:
            batch_op.create_check_constraint(
                "ck_alert_outbox_claim_generation_non_negative",
                "claim_generation >= 0",
            )
    else:
        op.create_check_constraint(
            "ck_alert_outbox_claim_generation_non_negative",
            "alert_outbox",
            "claim_generation >= 0",
        )

    # 2. Add HTTP status code and duration_ms telemetry to alert_deliveries
    op.add_column(
        "alert_deliveries",
        sa.Column("http_status", sa.Integer(), nullable=True),
    )
    op.add_column(
        "alert_deliveries",
        sa.Column("duration_ms", sa.Integer(), nullable=True),
    )
    if is_sqlite:
        with op.batch_alter_table("alert_deliveries") as batch_op:
            batch_op.create_check_constraint(
                "ck_alert_deliveries_http_status_range",
                "http_status IS NULL OR (http_status >= 100 AND http_status <= 599)",
            )
            batch_op.create_check_constraint(
                "ck_alert_deliveries_duration_ms_non_negative",
                "duration_ms IS NULL OR duration_ms >= 0",
            )
    else:
        op.create_check_constraint(
            "ck_alert_deliveries_http_status_range",
            "alert_deliveries",
            "http_status IS NULL OR (http_status >= 100 AND http_status <= 599)",
        )
        op.create_check_constraint(
            "ck_alert_deliveries_duration_ms_non_negative",
            "alert_deliveries",
            "duration_ms IS NULL OR duration_ms >= 0",
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("alert_deliveries") as batch_op:
            batch_op.drop_constraint(
                "ck_alert_deliveries_duration_ms_non_negative",
                type_="check",
            )
            batch_op.drop_constraint(
                "ck_alert_deliveries_http_status_range",
                type_="check",
            )
            batch_op.drop_column("duration_ms")
            batch_op.drop_column("http_status")

        with op.batch_alter_table("alert_outbox") as batch_op:
            batch_op.drop_constraint(
                "ck_alert_outbox_claim_generation_non_negative",
                type_="check",
            )
            batch_op.drop_column("claim_generation")
        return

    op.drop_constraint(
        "ck_alert_deliveries_duration_ms_non_negative",
        "alert_deliveries",
        type_="check",
    )
    op.drop_constraint(
        "ck_alert_deliveries_http_status_range",
        "alert_deliveries",
        type_="check",
    )
    op.drop_column("alert_deliveries", "duration_ms")
    op.drop_column("alert_deliveries", "http_status")

    op.drop_constraint(
        "ck_alert_outbox_claim_generation_non_negative",
        "alert_outbox",
        type_="check",
    )
    op.drop_column("alert_outbox", "claim_generation")
