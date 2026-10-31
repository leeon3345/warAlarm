"""Database package exports."""

from war_alarm.db.base import Base, NAMING_CONVENTION, UTCDateTime
from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    CollectionRun,
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
    SourceState,
)
from war_alarm.db.repositories import (
    claim_alert_outbox_batch,
    claim_source_records_for_processing,
    complete_alert_delivery,
    ensure_source_state,
    persist_records_and_advance_checkpoint,
    record_assessment_and_enqueue_alerts,
    record_collection_failure,
    should_advance_checkpoint,
)
from war_alarm.db.session import (
    create_db_engine,
    create_session_factory,
    session_scope,
)

__all__ = [
    "AlertDelivery",
    "AlertOutbox",
    "Base",
    "CollectionRun",
    "EventAssessment",
    "Incident",
    "IncidentSource",
    "NAMING_CONVENTION",
    "Source",
    "SourceRecord",
    "SourceState",
    "UTCDateTime",
    "claim_alert_outbox_batch",
    "claim_source_records_for_processing",
    "complete_alert_delivery",
    "create_db_engine",
    "create_session_factory",
    "ensure_source_state",
    "persist_records_and_advance_checkpoint",
    "record_assessment_and_enqueue_alerts",
    "record_collection_failure",
    "session_scope",
    "should_advance_checkpoint",
]
