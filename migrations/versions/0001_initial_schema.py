"""Initial OSINT crisis collection and alerting schema (9 core tables).

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-10-29

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONVariant = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BigIntVariant = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    # 1. sources
    op.create_table(
        "sources",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("source_type", sa.String(length=64), nullable=False),
        sa.Column("parser_type", sa.String(length=64), nullable=False),
        sa.Column("poll_interval_seconds", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_official", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("default_region", sa.String(length=128), nullable=True),
        sa.Column("policy_notes", sa.Text(), nullable=True),
        sa.Column("config_json", JSONVariant, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "poll_interval_seconds >= 30",
            name="ck_sources_poll_interval_min_30s",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sources"),
    )
    op.create_index("ix_sources_is_enabled", "sources", ["is_enabled"], unique=False)

    # 2. source_state
    op.create_table(
        "source_state",
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("checkpoint", sa.String(length=512), nullable=True),
        sa.Column("pagination_cursor", sa.String(length=512), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("etag", sa.String(length=256), nullable=True),
        sa.Column("last_modified", sa.String(length=256), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("health_status", sa.String(length=64), nullable=False, server_default="healthy"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name="ck_source_state_consecutive_failures_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name="fk_source_state_source_id_sources",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("source_id", name="pk_source_state"),
    )
    op.create_index(
        "ix_source_state_health_next_retry",
        "source_state",
        ["health_status", "next_retry_at"],
        unique=False,
    )

    # 3. source_records
    op.create_table(
        "source_records",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("external_id", sa.String(length=512), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("normalized_url", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body_or_summary", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "normalization_status",
            sa.String(length=64),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "processing_status",
            sa.String(length=64),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False),
        sa.Column("raw_payload", JSONVariant, nullable=True),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name="fk_source_records_source_id_sources",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_source_records"),
        sa.UniqueConstraint(
            "source_id",
            "dedupe_key",
            name="uq_source_records_source_dedupe_key",
        ),
    )
    op.create_index(
        "uq_source_records_source_external_id",
        "source_records",
        ["source_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.create_index(
        "ix_source_records_processing_queue",
        "source_records",
        ["processing_status", "locked_until", "observed_at"],
        unique=False,
    )
    op.create_index(
        "ix_source_records_source_published",
        "source_records",
        ["source_id", "published_at"],
        unique=False,
    )

    # 4. incidents
    op.create_table(
        "incidents",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("representative_title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("incident_type", sa.String(length=64), nullable=False),
        sa.Column("region", sa.String(length=128), nullable=True),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("severity", sa.String(length=64), nullable=False, server_default="info"),
        sa.Column(
            "verification_status",
            sa.String(length=64),
            nullable=False,
            server_default="unverified",
        ),
        sa.Column("status", sa.String(length=64), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_incidents"),
    )
    op.create_index(
        "ix_incidents_status_severity",
        "incidents",
        ["status", "severity"],
        unique=False,
    )
    op.create_index(
        "ix_incidents_region_last_observed",
        "incidents",
        ["region", "last_observed_at"],
        unique=False,
    )

    # 5. incident_sources
    op.create_table(
        "incident_sources",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("incident_id", sa.BigInteger(), nullable=False),
        sa.Column("source_record_id", sa.BigInteger(), nullable=False),
        sa.Column("link_reason", sa.Text(), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["incident_id"],
            ["incidents.id"],
            name="fk_incident_sources_incident_id_incidents",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_record_id"],
            ["source_records.id"],
            name="fk_incident_sources_source_record_id_source_records",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_incident_sources"),
        sa.UniqueConstraint(
            "incident_id",
            "source_record_id",
            name="uq_incident_sources_incident_record",
        ),
    )
    op.create_index(
        "ix_incident_sources_source_record_id",
        "incident_sources",
        ["source_record_id"],
        unique=False,
    )

    # 6. event_assessments
    op.create_table(
        "event_assessments",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("incident_id", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.String(length=32), nullable=False),
        sa.Column("rule_version", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=False),
        sa.Column("matched_conditions", JSONVariant, nullable=False),
        sa.Column("verification_status", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=64), nullable=False),
        sa.Column("assessed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["incident_id"],
            ["incidents.id"],
            name="fk_event_assessments_incident_id_incidents",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_event_assessments"),
    )
    op.create_index(
        "ix_event_assessments_incident_assessed_at",
        "event_assessments",
        ["incident_id", "assessed_at"],
        unique=False,
    )
    op.create_index(
        "ix_event_assessments_rule_id_version",
        "event_assessments",
        ["rule_id", "rule_version"],
        unique=False,
    )

    # 7. alert_outbox
    op.create_table(
        "alert_outbox",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("incident_id", sa.BigInteger(), nullable=False),
        sa.Column("assessment_id", sa.BigInteger(), nullable=True),
        sa.Column("channel", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=64), nullable=False, server_default="pending"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("payload", JSONVariant, nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_alert_outbox_attempt_count_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["assessment_id"],
            ["event_assessments.id"],
            name="fk_alert_outbox_assessment_id_event_assessments",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["incident_id"],
            ["incidents.id"],
            name="fk_alert_outbox_incident_id_incidents",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_alert_outbox"),
        sa.UniqueConstraint("idempotency_key", name="uq_alert_outbox_idempotency_key"),
    )
    op.create_index(
        "ix_alert_outbox_claimable",
        "alert_outbox",
        ["status", "next_attempt_at", "locked_until"],
        unique=False,
    )
    op.create_index(
        "ix_alert_outbox_incident_id",
        "alert_outbox",
        ["incident_id"],
        unique=False,
    )

    # 8. alert_deliveries
    op.create_table(
        "alert_deliveries",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("outbox_id", sa.BigInteger(), nullable=False),
        sa.Column("channel", sa.String(length=64), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result", sa.String(length=64), nullable=False),
        sa.Column("external_message_id", sa.String(length=255), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["outbox_id"],
            ["alert_outbox.id"],
            name="fk_alert_deliveries_outbox_id_alert_outbox",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_alert_deliveries"),
    )
    op.create_index(
        "ix_alert_deliveries_outbox_attempted",
        "alert_deliveries",
        ["outbox_id", "attempted_at"],
        unique=False,
    )

    # 9. collection_runs
    op.create_table(
        "collection_runs",
        sa.Column("id", BigIntVariant, autoincrement=True, nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("new_records_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failure_type", sa.String(length=64), nullable=False, server_default="none"),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "fetched_count >= 0",
            name="ck_collection_runs_fetched_count_non_negative",
        ),
        sa.CheckConstraint(
            "new_records_count >= 0",
            name="ck_collection_runs_new_records_count_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name="fk_collection_runs_source_id_sources",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_collection_runs"),
    )
    op.create_index(
        "ix_collection_runs_source_started",
        "collection_runs",
        ["source_id", "started_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_collection_runs_source_started", table_name="collection_runs")
    op.drop_table("collection_runs")

    op.drop_index("ix_alert_deliveries_outbox_attempted", table_name="alert_deliveries")
    op.drop_table("alert_deliveries")

    op.drop_index("ix_alert_outbox_incident_id", table_name="alert_outbox")
    op.drop_index("ix_alert_outbox_claimable", table_name="alert_outbox")
    op.drop_table("alert_outbox")

    op.drop_index("ix_event_assessments_rule_id_version", table_name="event_assessments")
    op.drop_index("ix_event_assessments_incident_assessed_at", table_name="event_assessments")
    op.drop_table("event_assessments")

    op.drop_index("ix_incident_sources_source_record_id", table_name="incident_sources")
    op.drop_table("incident_sources")

    op.drop_index("ix_incidents_region_last_observed", table_name="incidents")
    op.drop_index("ix_incidents_status_severity", table_name="incidents")
    op.drop_table("incidents")

    op.drop_index("ix_source_records_source_published", table_name="source_records")
    op.drop_index("ix_source_records_processing_queue", table_name="source_records")
    op.drop_index("uq_source_records_source_external_id", table_name="source_records")
    op.drop_table("source_records")

    op.drop_index("ix_source_state_health_next_retry", table_name="source_state")
    op.drop_table("source_state")

    op.drop_index("ix_sources_is_enabled", table_name="sources")
    op.drop_table("sources")
