"""T19-B: AI dissent below CRITICAL holds automatic dispatch; CRITICAL still dispatches with the dissent label."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.config import Settings
from war_alarm.db.models import AlertOutbox, EventAssessment, Source, SourceRecord
from war_alarm.domain.enums import (
    AssessmentAction,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
)
from war_alarm.engine.service import IncidentEngineService
from war_alarm.pipeline.base import NormalizedIncidentCandidate

T0 = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
DISSENT = {
    "provider": "gemini", "model": "m", "prompt_version": "t19-v1", "cached": False, "is_active_risk": False,
    "exclude_reason": "human_interest_lifestyle", "report_kind": "other", "risk_domain": "irrelevant",
    "incident_type": "general_alert", "theater": "korea_peninsula", "event_location": "", "location_role": "none",
    "severity_hint": "info", "market_relevance": "none", "affected_sectors": [], "reason_ko": "비위험", "ai_dissent": True,
}


def _seed(factory: sessionmaker[Session], title: str, *, dissent: bool, tag: str) -> None:
    with factory() as session:
        session.add(
            Source(id="src_official", name="official", url="https://example.gov/feed", source_type=SourceType.RSS,
                   parser_type=ParserType.RSS_ATOM, is_official=True)
        )
        rec = SourceRecord(
            source_id="src_official", title=title, normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED, dedupe_key=f"t19b:{tag}",
            link_status=LinkStatus.PENDING, claim_generation=0, link_attempt_count=0,
        )
        session.add(rec)
        session.flush()
        cand = NormalizedIncidentCandidate(
            record_id=rec.id, source_id="src_official", title=title, summary="울릉군에 경보가 발령됐다", content_text=f"{title}\n\n울릉군에 경보가 발령됐다",
            observed_at=T0, published_at=T0, event_time=T0, is_official=True, incident_type="air_raid",
            primary_region="울릉도", regions=["울릉도"], keywords=["경보"], normalized_at=T0, location_role="occurred_at",
            report_kind="event", ai_classification=DISSENT if dissent else None, needs_ai_review=dissent,
            map_eligible=True, map_exclusion_reason=None,  # as persisted by the real overlay path (validator skipped)
        )
        rec.normalized_payload = cand.model_dump(mode="json")
        session.commit()


def _run(factory: sessionmaker[Session]) -> None:
    IncidentEngineService(factory, settings=Settings(environment="testing", alert_channels=["telegram_ops"])).run_once()


@pytest.mark.postgres
def test_official_high_with_dissent_holds_dispatch(pg_session_factory: sessionmaker[Session]) -> None:
    _seed(pg_session_factory, "울릉도 경계경보 발령", dissent=True, tag="high-d")
    _run(pg_session_factory)
    with pg_session_factory() as session:
        assert list(session.scalars(select(AlertOutbox)).all()) == []
        asm = session.scalars(select(EventAssessment)).one()
        assert asm.severity.value == "high"
        assert asm.action == AssessmentAction.LOG_ONLY
        assert asm.matched_conditions["dispatch_held"] == "ai_dissent"
        assert asm.matched_conditions["ai_dissent"] is True and asm.matched_conditions["needs_ai_review"] is True


@pytest.mark.postgres
def test_official_critical_with_dissent_dispatches_with_label(pg_session_factory: sessionmaker[Session]) -> None:
    _seed(pg_session_factory, "울릉도 공습경보 발령", dissent=True, tag="crit-d")
    _run(pg_session_factory)
    with pg_session_factory() as session:
        rows = list(session.scalars(select(AlertOutbox)).all())
        assert len(rows) == 1
        assert rows[0].payload["ai_dissent"] is True
        asm = session.scalars(select(EventAssessment)).one()
        assert asm.severity.value == "critical" and asm.action == AssessmentAction.URGENT_ALERT
        assert "dispatch_held" not in asm.matched_conditions


@pytest.mark.postgres
def test_official_high_without_dissent_still_dispatches(pg_session_factory: sessionmaker[Session]) -> None:
    _seed(pg_session_factory, "울릉도 경계경보 발령", dissent=False, tag="high-n")
    _run(pg_session_factory)
    with pg_session_factory() as session:
        rows = list(session.scalars(select(AlertOutbox)).all())
        assert len(rows) == 1 and "ai_dissent" not in rows[0].payload
        asm = session.scalars(select(EventAssessment)).one()
        assert asm.severity.value == "high" and asm.action == AssessmentAction.STANDARD_ALERT
        assert "dispatch_held" not in asm.matched_conditions
