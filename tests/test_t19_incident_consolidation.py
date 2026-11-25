"""T19 Step 6: duplicate-incident consolidation is bounded, outbox-safe, scheduled and exposed through the CLI."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.cli import consolidate_incidents
from war_alarm.config import Settings
from war_alarm.db.models import AlertOutbox, Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import consolidate_duplicate_incidents
from war_alarm.domain.enums import (
    AlertOutboxStatus,
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now
from war_alarm.orchestrator.job import JobStatus
from war_alarm.orchestrator.scheduler import PipelineOrchestrator

NOW = utc_now()
ULLEUNG_TITLE = "러 군용기, 울릉도 코앞까지 접근…주민 대피 사이렌 울려"


class _Builder:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._sources: set[str] = set()
        self._seq = 0

    def _source(self, source_id: str) -> None:
        if source_id in self._sources:
            return
        self.session.add(
            Source(
                id=source_id, name=source_id, url=f"https://example.test/{source_id}",
                source_type=SourceType.RSS, parser_type=ParserType.RSS_ATOM, is_official=False,
            )
        )
        self.session.flush()
        self._sources.add(source_id)

    def incident(
        self,
        title: str,
        *,
        source_id: str,
        region: str | None = "울릉도",
        incident_type: str = "air_raid",
        observed_hours_ago: float = 1.0,
        report_kind: str = "event",
        severity: SeverityLevel = SeverityLevel.HIGH,
        corrected: bool = False,
    ) -> Incident:
        self._source(source_id)
        self._seq += 1
        observed = NOW - timedelta(hours=observed_hours_ago)
        rec = SourceRecord(
            source_id=source_id, title=title, normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED, dedupe_key=f"t19c:{self._seq}",
        )
        self.session.add(rec)
        self.session.flush()
        inc = Incident(
            representative_title=title, summary=title, incident_type=incident_type, region=region,
            report_kind=report_kind, map_eligible=report_kind == "event" and bool(region),
            map_exclusion_reason=None, severity=severity, verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE, first_observed_at=observed, last_observed_at=observed,
            event_time=observed, created_at=observed, updated_at=observed,
        )
        if corrected:
            inc.corrected_at = observed
            inc.correction_note = "정정 보도"
        self.session.add(inc)
        self.session.flush()
        self.session.add(IncidentSource(incident_id=inc.id, source_record_id=rec.id, link_reason="t19", linked_at=observed))
        self.session.flush()
        return inc

    def outbox(self, inc: Incident, status: AlertOutboxStatus, key: str) -> AlertOutbox:
        row = AlertOutbox(
            incident_id=inc.id, channel="telegram_ops", idempotency_key=key, status=status,
            next_attempt_at=NOW, payload={"incident_id": inc.id},
            locked_until=NOW + timedelta(minutes=2) if status == AlertOutboxStatus.PROCESSING else None,
        )
        self.session.add(row)
        self.session.flush()
        return row


def _count(session: Session, model) -> int:
    return int(session.scalar(select(func.count()).select_from(model)) or 0)


@pytest.mark.postgres
def test_merges_duplicates_repoints_outbox_and_never_creates_alerts(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        primary = b.incident(ULLEUNG_TITLE, source_id="src_a", severity=SeverityLevel.CRITICAL, observed_hours_ago=3)
        dup1 = b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2)
        dup2 = b.incident(ULLEUNG_TITLE + " - 채널A", source_id="src_c", observed_hours_ago=1)
        reaction = b.incident("외교부, 러 군용기 카디즈 진입에 유감 표명", source_id="src_a", region=None,
                              report_kind="reaction", observed_hours_ago=1)
        other_region = b.incident(ULLEUNG_TITLE, source_id="src_a", region="백령도", observed_hours_ago=1)
        stale = b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=24 * 6)
        sent = b.outbox(primary, AlertOutboxStatus.SENT, "k:sent")
        pending = b.outbox(dup1, AlertOutboxStatus.PENDING, "k:pending")
        session.commit()
        ids = dict(primary=primary.id, dup1=dup1.id, dup2=dup2.id, reaction=reaction.id,
                   other=other_region.id, stale=stale.id, sent=sent.id, pending=pending.id)
        outbox_ids_before = {sent.id, pending.id}

    with pg_session_factory() as session:
        stats = consolidate_duplicate_incidents(session)
        session.commit()
    assert stats["merged_incidents"] == 2
    assert stats["skipped_processing"] == 0
    assert {(p["merged_id"], p["into_id"]) for p in stats["plan"]} == {
        (ids["dup1"], ids["primary"]), (ids["dup2"], ids["primary"]),
    }

    with pg_session_factory() as session:
        remaining = set(session.scalars(select(Incident.id)).all())
        # the reaction (no region), the other-region incident and the out-of-window one are never merged
        assert remaining == {ids["primary"], ids["reaction"], ids["other"], ids["stale"]}
        survivor = session.get(Incident, ids["primary"])
        assert survivor is not None and survivor.severity == SeverityLevel.CRITICAL
        assert survivor.verification_status == VerificationStatus.MULTI_SOURCE_CONFIRMED
        assert _count(session, IncidentSource) == 6
        assert len(session.scalars(select(IncidentSource).where(IncidentSource.incident_id == ids["primary"])).all()) == 3
        # outbox: same rows, all re-pointed to the survivor, nothing new was enqueued, nothing re-sent
        rows = session.scalars(select(AlertOutbox)).all()
        assert {r.id for r in rows} == outbox_ids_before
        assert {r.incident_id for r in rows} == {ids["primary"]}
        assert {r.status for r in rows} == {AlertOutboxStatus.SENT, AlertOutboxStatus.PENDING}


@pytest.mark.postgres
def test_processing_outbox_incidents_are_skipped_until_released(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        first = b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=3)
        second = b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2)
        leased = b.outbox(second, AlertOutboxStatus.PROCESSING, "k:leased")
        session.commit()
        first_id, second_id, leased_id = first.id, second.id, leased.id

    with pg_session_factory() as session:
        stats = consolidate_duplicate_incidents(session)
        session.commit()
    assert stats["merged_incidents"] == 0
    assert stats["skipped_processing"] == 1
    with pg_session_factory() as session:
        assert set(session.scalars(select(Incident.id)).all()) == {first_id, second_id}
        assert session.get(AlertOutbox, leased_id).incident_id == second_id  # the leased row was not re-pointed

    # the notifier finishes: next pass may merge
    with pg_session_factory() as session:
        session.get(AlertOutbox, leased_id).status = AlertOutboxStatus.SENT
        session.commit()
    with pg_session_factory() as session:
        stats = consolidate_duplicate_incidents(session)
        session.commit()
    assert stats["merged_incidents"] == 1
    with pg_session_factory() as session:
        assert set(session.scalars(select(Incident.id)).all()) == {first_id}
        assert session.get(AlertOutbox, leased_id).incident_id == first_id


@pytest.mark.postgres
def test_pass_is_bounded_by_max_incidents_and_since_hours(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        for hours_ago in (6, 5, 4, 3, 2, 1):  # six identical headlines, oldest first
            b.incident(ULLEUNG_TITLE, source_id=f"src_{hours_ago}", observed_hours_ago=hours_ago)
        session.commit()

    with pg_session_factory() as session:
        stats = consolidate_duplicate_incidents(session, max_incidents=3)
        session.rollback()
    assert stats["scanned"] == 3, "only the newest 3 incidents are examined"
    assert stats["merged_incidents"] == 2

    with pg_session_factory() as session:
        stats = consolidate_duplicate_incidents(session, since_hours=2)
        session.rollback()
    assert stats["scanned"] == 1, "only incidents observed within the last 2h are examined"
    assert stats["merged_incidents"] == 0


@pytest.mark.postgres
def test_correction_and_its_alert_silence_survive_a_merge(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        primary = b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=3)
        corrected_dup = b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2, corrected=True)
        session.commit()
        primary_id = primary.id
        assert corrected_dup.corrected_at is not None
    with pg_session_factory() as session:
        consolidate_duplicate_incidents(session)
        session.commit()
    with pg_session_factory() as session:
        survivor = session.get(Incident, primary_id)
        assert survivor is not None
        assert survivor.corrected_at is not None and survivor.correction_note == "정정 보도"


@pytest.mark.postgres
def test_outbox_fk_restrict_still_protects_unmerged_deletes(pg_session_factory: sessionmaker[Session]) -> None:
    """Sanity: the RESTRICT FK that motivated the re-pointing flow is real (deleting with live outbox rows fails)."""
    with pg_session_factory() as session:
        b = _Builder(session)
        inc = b.incident(ULLEUNG_TITLE, source_id="src_a")
        b.outbox(inc, AlertOutboxStatus.PENDING, "k:fk")
        session.commit()
        inc_id = inc.id
    with pg_session_factory() as session:
        with pytest.raises(IntegrityError):
            session.delete(session.get(Incident, inc_id))
            session.flush()
        session.rollback()


@pytest.mark.postgres
def test_cli_helper_dry_run_changes_nothing_and_apply_persists(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=3)
        b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2)
        session.commit()

    with pg_session_factory() as session:
        plan = consolidate_incidents(session, hours=72, apply=False)
        session.rollback()  # exactly what `main()` does without --apply
        assert plan["apply"] is False and plan["merged_incidents"] == 1 and len(plan["plan"]) == 1
    with pg_session_factory() as session:
        assert _count(session, Incident) == 2

    with pg_session_factory() as session:
        res = consolidate_incidents(session, hours=72, apply=True)
        session.commit()
        assert res["merged_incidents"] == 1
    with pg_session_factory() as session:
        assert _count(session, Incident) == 1


@pytest.mark.postgres
def test_scheduler_registers_and_runs_the_consolidation_job(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        b = _Builder(session)
        b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=3)
        b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2)
        session.commit()

    settings = Settings(environment="testing", incident_consolidation_interval_sec=600)
    orchestrator = PipelineOrchestrator(settings=settings, session_factory=pg_session_factory)
    job = orchestrator.get_job("consolidate_incidents")
    assert job is not None and job.interval_seconds == 600 and job.run_on_startup is False
    result = orchestrator.run_job("consolidate_incidents")
    assert result.status == JobStatus.SUCCESS
    with pg_session_factory() as session:
        assert _count(session, Incident) == 1


def test_scheduler_job_can_be_disabled_and_needs_a_session_factory() -> None:
    off = PipelineOrchestrator(settings=Settings(environment="testing", incident_consolidation_interval_sec=0),
                               session_factory=object())  # type: ignore[arg-type]
    assert off.get_job("consolidate_incidents") is None
    no_db = PipelineOrchestrator(settings=Settings(environment="testing"))
    assert no_db.get_job("consolidate_incidents") is None


@pytest.mark.postgres
def test_failed_pass_rolls_back_completely(pg_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    import war_alarm.db.repositories as repo

    with pg_session_factory() as session:
        b = _Builder(session)
        b.incident(ULLEUNG_TITLE, source_id="src_a", observed_hours_ago=3)
        b.incident(ULLEUNG_TITLE, source_id="src_b", observed_hours_ago=2)
        session.commit()

    real = repo.consolidate_duplicate_incidents

    def _merge_then_explode(session, **kwargs):
        real(session, **kwargs)  # performs the merge inside the job's transaction ...
        raise RuntimeError("boom after merge")  # ... then the pass fails

    monkeypatch.setattr("war_alarm.orchestrator.scheduler.consolidate_duplicate_incidents", _merge_then_explode)
    orchestrator = PipelineOrchestrator(
        settings=Settings(environment="testing"), session_factory=pg_session_factory
    )
    result = orchestrator.run_job("consolidate_incidents")
    assert result.status == JobStatus.FAILED
    with pg_session_factory() as session:
        assert _count(session, Incident) == 2, "a failed pass must not leave a half-applied merge"
