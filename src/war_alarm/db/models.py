"""SQLAlchemy 2.0 ORM models for the 9 core tables (T01).

Implements Blueprint Section 5.1 & 5.2:
1. `sources`
2. `source_state`
3. `source_records`
4. `incidents`
5. `incident_sources`
6. `event_assessments`
7. `alert_outbox`
8. `alert_deliveries`
9. `collection_runs`
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from war_alarm.db.base import Base, UTCDateTime
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    CollectionFailureType,
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now

# Cross-dialect JSON column: uses JSONB on PostgreSQL and standard JSON elsewhere.
JSONVariant = JSON().with_variant(JSONB(), "postgresql")


def _enum_type(enum_cls: type, name: str) -> SAEnum:
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        length=64,
        validate_strings=True,
        values_callable=lambda cls: [member.value for member in cls],
    )


class Source(Base):
    """1. `sources` — Upstream OSINT source definitions and policies (Section 5.1)."""

    __tablename__ = "sources"
    __table_args__ = (
        CheckConstraint("poll_interval_seconds >= 30", name="poll_interval_min_30s"),
        Index("ix_sources_is_enabled", "is_enabled"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[SourceType] = mapped_column(
        _enum_type(SourceType, "source_type_enum"),
        nullable=False,
    )
    parser_type: Mapped[ParserType] = mapped_column(
        _enum_type(ParserType, "parser_type_enum"),
        nullable=False,
    )
    poll_interval_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=300,
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_official: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_region: Mapped[str | None] = mapped_column(String(128), nullable=True)
    policy_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    config_json: Mapped[dict[str, Any] | None] = mapped_column(JSONVariant, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    state: Mapped[SourceState | None] = relationship(
        "SourceState",
        back_populates="source",
        uselist=False,
        cascade="all, delete-orphan",
    )
    records: Mapped[list[SourceRecord]] = relationship(
        "SourceRecord",
        back_populates="source",
    )
    collection_runs: Mapped[list[CollectionRun]] = relationship(
        "CollectionRun",
        back_populates="source",
        cascade="all, delete-orphan",
    )


class SourceState(Base):
    """2. `source_state` — Per-source checkpoint, HTTP conditional headers, and health (Section 3.3 & 5.1)."""

    __tablename__ = "source_state"
    __table_args__ = (
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_non_negative"),
        CheckConstraint("consecutive_empty_count >= 0", name="consecutive_empty_count_non_negative"),
        Index("ix_source_state_health_next_retry", "health_status", "next_retry_at"),
        Index("ix_source_state_next_poll_claim", "next_poll_at", "locked_until", "health_status"),
    )

    source_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    checkpoint: Mapped[str | None] = mapped_column(String(512), nullable=True)
    pagination_cursor: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_seen_published_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    etag: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(256), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consecutive_empty_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_non_empty_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    next_poll_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    health_status: Mapped[SourceHealthStatus] = mapped_column(
        _enum_type(SourceHealthStatus, "source_health_status_enum"),
        nullable=False,
        default=SourceHealthStatus.HEALTHY,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    source: Mapped[Source] = relationship("Source", back_populates="state")


class SourceRecord(Base):
    """3. `source_records` — Persisted raw OSINT records and persistent processing queue (Section 3.4, 3.5, 4.4, 5.1)."""

    __tablename__ = "source_records"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "dedupe_key",
            name="uq_source_records_source_dedupe_key",
        ),
        Index(
            "uq_source_records_source_external_id",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        Index(
            "ix_source_records_processing_queue",
            "processing_status",
            "locked_until",
            "observed_at",
        ),
        Index(
            "ix_source_records_source_published",
            "source_id",
            "published_at",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_source_records_attempt_count_non_negative",
        ),
        CheckConstraint(
            "link_attempt_count >= 0",
            name="ck_source_records_link_attempt_count_non_negative",
        ),
        CheckConstraint(
            "claim_generation >= 0",
            name="ck_source_records_claim_generation_non_negative",
        ),
        Index(
            "ix_source_records_pending_retry",
            "processing_status",
            "next_retry_at",
            "locked_until",
        ),
        Index(
            "ix_source_records_link_queue",
            "link_status",
            "link_next_retry_at",
            "link_locked_until",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("sources.id", ondelete="RESTRICT"),
        nullable=False,
    )
    external_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body_or_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Distinct UTC timestamps (Blueprint Section 3.5)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    event_time: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    normalization_status: Mapped[NormalizationStatus] = mapped_column(
        _enum_type(NormalizationStatus, "normalization_status_enum"),
        nullable=False,
        default=NormalizationStatus.PENDING,
    )
    processing_status: Mapped[RecordProcessingStatus] = mapped_column(
        _enum_type(RecordProcessingStatus, "record_processing_status_enum"),
        nullable=False,
        default=RecordProcessingStatus.PENDING,
    )
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONVariant, nullable=True)

    # T04: Normalization payload and persistent retry queue fields
    normalized_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONVariant, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # T05: Incident Linking persistent queue, fencing token, and state fields
    claim_generation: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
    )
    link_status: Mapped[LinkStatus] = mapped_column(
        _enum_type(LinkStatus, "link_status_enum"),
        nullable=False,
        default=LinkStatus.PENDING,
    )
    link_attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    link_locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    link_next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    link_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    source: Mapped[Source] = relationship("Source", back_populates="records")
    incident_links: Mapped[list[IncidentSource]] = relationship(
        "IncidentSource",
        back_populates="source_record",
    )


class Incident(Base):
    """4. `incidents` — Aggregated crisis/safety incidents across sources (Section 5.1)."""

    __tablename__ = "incidents"
    __table_args__ = (
        Index("ix_incidents_status_severity", "status", "severity"),
        Index("ix_incidents_region_last_observed", "region", "last_observed_at"),
        Index("ix_incidents_event_time", "event_time"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    representative_title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    incident_type: Mapped[str] = mapped_column(String(64), nullable=False)
    region: Mapped[str | None] = mapped_column(String(128), nullable=True)
    report_kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="event",
        server_default=text("'event'"),
    )
    map_eligible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    map_exclusion_reason: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    first_observed_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    last_observed_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    event_time: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    severity: Mapped[SeverityLevel] = mapped_column(
        _enum_type(SeverityLevel, "severity_level_enum"),
        nullable=False,
        default=SeverityLevel.INFO,
    )
    verification_status: Mapped[VerificationStatus] = mapped_column(
        _enum_type(VerificationStatus, "verification_status_enum"),
        nullable=False,
        default=VerificationStatus.UNVERIFIED,
    )
    status: Mapped[IncidentStatus] = mapped_column(
        _enum_type(IncidentStatus, "incident_status_enum"),
        nullable=False,
        default=IncidentStatus.ACTIVE,
    )
    # T19 Step 4: a later correction / false-alarm report was linked to this incident. Once set, no NEW
    # alert_outbox rows are created for the incident (already-sent alerts are never touched).
    correction_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    corrected_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # T21 Step 0: 'alert_misfire' (alert text was wrong, event real: alerts keep flowing) or 'incident_denial'
    # (event denied: alerts suppressed). NULL on a corrected row = legacy, treated as 'incident_denial'.
    correction_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    source_links: Mapped[list[IncidentSource]] = relationship(
        "IncidentSource",
        back_populates="incident",
        cascade="all, delete-orphan",
    )
    assessments: Mapped[list[EventAssessment]] = relationship(
        "EventAssessment",
        back_populates="incident",
        cascade="all, delete-orphan",
    )
    alerts: Mapped[list[AlertOutbox]] = relationship(
        "AlertOutbox",
        back_populates="incident",
    )

    def __init__(self, **kwargs: Any) -> None:
        if "report_kind" not in kwargs:
            from war_alarm.pipeline.normalizer import classify_report_kind

            title = str(kwargs.get("representative_title") or "")
            summary = kwargs.get("summary")
            kwargs["report_kind"] = classify_report_kind(title, summary)

        if "map_eligible" not in kwargs and "map_exclusion_reason" not in kwargs:
            from war_alarm.pipeline.normalizer import evaluate_map_eligibility, is_digest_article

            inc_type = str(kwargs.get("incident_type") or "general_alert")
            region = kwargs.get("region")
            rep_kind = str(kwargs.get("report_kind") or "event")
            title = str(kwargs.get("representative_title") or "")
            eligible, reason = evaluate_map_eligibility(
                incident_type=inc_type,
                primary_region=region,
                report_kind=rep_kind,
                is_digest=is_digest_article(title),
                check_age_gate=False,
            )
            kwargs["map_eligible"] = eligible
            kwargs["map_exclusion_reason"] = reason
        super().__init__(**kwargs)


class IncidentSource(Base):
    """5. `incident_sources` — Many-to-many link between incidents and raw source records (Section 5.1)."""

    __tablename__ = "incident_sources"
    __table_args__ = (
        UniqueConstraint(
            "incident_id",
            "source_record_id",
            name="uq_incident_sources_incident_record",
        ),
        Index("ix_incident_sources_source_record_id", "source_record_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_record_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("source_records.id", ondelete="RESTRICT"),
        nullable=False,
    )
    link_reason: Mapped[str] = mapped_column(Text, nullable=False)
    linked_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )

    incident: Mapped[Incident] = relationship("Incident", back_populates="source_links")
    source_record: Mapped[SourceRecord] = relationship(
        "SourceRecord",
        back_populates="incident_links",
    )


class EventAssessment(Base):
    """6. `event_assessments` — Versioned rule evaluation records (Section 5.1 & 6.2)."""

    __tablename__ = "event_assessments"
    __table_args__ = (
        Index("ix_event_assessments_incident_assessed_at", "incident_id", "assessed_at"),
        Index("ix_event_assessments_rule_id_version", "rule_id", "rule_version"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
    )
    rule_id: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_version: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[AssessmentAction] = mapped_column(
        _enum_type(AssessmentAction, "assessment_action_enum"),
        nullable=False,
    )
    decision_reason: Mapped[str] = mapped_column(Text, nullable=False)
    matched_conditions: Mapped[dict[str, Any]] = mapped_column(
        JSONVariant,
        nullable=False,
        default=dict,
    )
    verification_status: Mapped[VerificationStatus] = mapped_column(
        _enum_type(VerificationStatus, "verification_status_enum"),
        nullable=False,
    )
    severity: Mapped[SeverityLevel] = mapped_column(
        _enum_type(SeverityLevel, "severity_level_enum"),
        nullable=False,
    )
    assessed_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )

    incident: Mapped[Incident] = relationship("Incident", back_populates="assessments")


class AlertOutbox(Base):
    """7. `alert_outbox` — Persistent alert delivery queue with idempotency and lock expiry (Section 5.1, 6.3, 7.1)."""

    __tablename__ = "alert_outbox"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_alert_outbox_idempotency_key"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        CheckConstraint("claim_generation >= 0", name="claim_generation_non_negative"),
        Index(
            "ix_alert_outbox_claimable",
            "status",
            "next_attempt_at",
            "locked_until",
        ),
        Index("ix_alert_outbox_incident_id", "incident_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("incidents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assessment_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("event_assessments.id", ondelete="SET NULL"),
        nullable=True,
    )
    channel: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[AlertOutboxStatus] = mapped_column(
        _enum_type(AlertOutboxStatus, "alert_outbox_status_enum"),
        nullable=False,
        default=AlertOutboxStatus.PENDING,
    )
    claim_generation: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONVariant,
        nullable=False,
        default=dict,
    )
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    incident: Mapped[Incident] = relationship("Incident", back_populates="alerts")
    deliveries: Mapped[list[AlertDelivery]] = relationship(
        "AlertDelivery",
        back_populates="outbox",
        cascade="all, delete-orphan",
    )


class AlertDelivery(Base):
    """8. `alert_deliveries` — Immutable log of external notification attempts (Section 5.1 & 7.2)."""

    __tablename__ = "alert_deliveries"
    __table_args__ = (
        CheckConstraint(
            "http_status IS NULL OR (http_status >= 100 AND http_status <= 599)",
            name="http_status_range",
        ),
        CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="duration_ms_non_negative",
        ),
        Index("ix_alert_deliveries_outbox_attempted", "outbox_id", "attempted_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    outbox_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("alert_outbox.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(String(64), nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    result: Mapped[AlertDeliveryResult] = mapped_column(
        _enum_type(AlertDeliveryResult, "alert_delivery_result_enum"),
        nullable=False,
    )
    external_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    outbox: Mapped[AlertOutbox] = relationship("AlertOutbox", back_populates="deliveries")


class CollectionRun(Base):
    """9. `collection_runs` — Audit and telemetry log per source fetch execution (Section 5.1 & 10)."""

    __tablename__ = "collection_runs"
    __table_args__ = (
        CheckConstraint("fetched_count >= 0", name="fetched_count_non_negative"),
        CheckConstraint("new_records_count >= 0", name="new_records_count_non_negative"),
        Index("ix_collection_runs_source_started", "source_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    fetched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    new_records_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure_type: Mapped[CollectionFailureType] = mapped_column(
        _enum_type(CollectionFailureType, "collection_failure_type_enum"),
        nullable=False,
        default=CollectionFailureType.NONE,
    )
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    source: Mapped[Source] = relationship("Source", back_populates="collection_runs")


class PipelineStageHeartbeat(Base):
    """10. `pipeline_stage_heartbeats` — Cross-process watchdog stage telemetry (T08).

    Stores the latest heartbeat timestamp and status for each pipeline stage.
    Contains strictly zero incident data, raw exceptions, or PII.
    """

    __tablename__ = "pipeline_stage_heartbeats"

    stage: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    last_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="healthy",
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class NotificationPreference(Base):
    """11. `notification_preferences` — Operator/user outbound alert filter settings."""

    __tablename__ = "notification_preferences"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False, default="all")
    min_severity: Mapped[str] = mapped_column(String(32), nullable=False, default="caution")
    allowed_domains: Mapped[list[str]] = mapped_column(JSONVariant, nullable=False, default=list)
    muted_keywords: Mapped[list[str]] = mapped_column(JSONVariant, nullable=False, default=list)
    allow_single_source_high: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class TelemetrySnapshot(Base):
    """12. `telemetry_snapshots` — Time-series snapshots of live OSINT sensors for 24h/48h/7d/30d trend analysis."""

    __tablename__ = "telemetry_snapshots"
    __table_args__ = (
        Index("ix_telemetry_snapshots_scope_recorded_at", "scope", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False, default="korea_impact")
    recorded_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utc_now,
    )
    military_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    civilian_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gps_low_nacp_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gps_checked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    coastal_ais_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    aisstream_sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tanker_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    korea_tanker_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    warship_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gfw_chn_fishing_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    gfw_sar_dark_detections: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gfw_presence_cells: Mapped[int | None] = mapped_column(Integer, nullable=True)
    earthquake_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    space_weather_kp: Mapped[float | None] = mapped_column(Float, nullable=True)
    brent_crude: Mapped[float | None] = mapped_column(Float, nullable=True)
    usd_krw: Mapped[float | None] = mapped_column(Float, nullable=True)
    kospi: Mapped[float | None] = mapped_column(Float, nullable=True)
    elevated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(
        JSONVariant,
        nullable=False,
        default=dict,
    )
