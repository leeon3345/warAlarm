"""Top-level repository module re-exporting IncidentRepository and transactional DB helpers (T13)."""

from __future__ import annotations

from war_alarm.db.repositories import (
    DEFAULT_MAP_RETENTION_DAYS,
    DEFAULT_MAP_SEVERITIES,
    VERIFICATION_LABELS_KO,
    IncidentRepository,
    MapIncidentRecord,
    get_incident_detail_with_provenance,
    list_active_map_incidents,
    list_incidents_paginated,
    list_unlocated_map_events,
    query_clustered_map_incidents_and_unlocated,
)

__all__ = [
    "DEFAULT_MAP_RETENTION_DAYS",
    "DEFAULT_MAP_SEVERITIES",
    "VERIFICATION_LABELS_KO",
    "IncidentRepository",
    "MapIncidentRecord",
    "get_incident_detail_with_provenance",
    "list_active_map_incidents",
    "list_incidents_paginated",
    "list_unlocated_map_events",
    "query_clustered_map_incidents_and_unlocated",
]
