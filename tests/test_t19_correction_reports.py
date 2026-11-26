"""T19 Step 4: correction / false-alarm reports mark the original incident and stop NEW alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.config import Settings
from war_alarm.db.models import AlertOutbox, Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import list_corrected_incident_ids, list_incidents_paginated
from war_alarm.domain.enums import (
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.engine.service import IncidentEngineService
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier import classify_candidate_priority
from war_alarm.pipeline.normalizer import RecordNormalizer, classify_report_kind, is_correction_report

T0 = datetime(2026, 11, 24, 8, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("이른 아침 경계경보에 놀란 울릉 주민…재난문자오류, 혼란 가중(종합)", None),
        ("러시아기를 북한기로, 훈련을 실제로…반복되는 재난문자 오류", None),
        ("북 항공기도 영공 침범도 '오류'…울릉 문자 혼선, 왜", "오늘 아침 경북 울릉군에 경계경보가 발령됐습니다."),
        ("공습경보 오발령 사과…정정 문자 발송", None),
        ("민방위 사이렌 잘못 발송…시청 \"사실무근 해프닝\"", None),
    ],
)
def test_real_false_alarm_headlines_are_corrections(title: str, body: str | None) -> None:
    assert is_correction_report(title, body) is True
    assert classify_report_kind(title, body) == "correction"


@pytest.mark.parametrize(
    "title",
    [
        '행안부 "울릉 경계경보 오발령 아냐…실제 상황"',  # negated: it was real
        "성균관대 수시 논술, 시험 도중 출제 오류 정정 [자막뉴스]",  # correction, but of an exam: no alert context
        "시스템 오류로 은행 앱 먹통",  # error without alert context
        "러 군용기, 울릉도 코앞까지 접근…주민 대피 사이렌 울려",  # genuine event
        "北, 동해로 SRBM 수발 쏴",
    ],
)
def test_genuine_events_and_non_alert_corrections_are_not_flagged(title: str) -> None:
    assert is_correction_report(title) is False
    assert classify_report_kind(title) != "correction"


def test_normalizer_emits_correction_without_map_marker_or_llm_quota() -> None:
    from types import SimpleNamespace

    record = SimpleNamespace(
        id=7001,
        source_id="kr-yonhap-nk-rss",
        title="이른 아침 경계경보에 놀란 울릉 주민…재난문자오류, 혼란 가중(종합)",
        body_or_summary="울릉군에 경계경보 재난문자가 잘못 발송되어 주민들이 대피했다.",
        published_at=T0,
        observed_at=T0,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR20261124007001",
    )
    cand = RecordNormalizer().normalize(record, now=T0 + timedelta(minutes=5))
    assert cand.report_kind == "correction"
    assert cand.map_eligible is False
    assert classify_candidate_priority(cand) == 0


# ---------------------------------------------------------------------------
# Engine flow (PostgreSQL)
# ---------------------------------------------------------------------------
def _candidate(
    record_id: int,
    source_id: str,
    title: str,
    *,
    region: str | None,
    observed_at: datetime,
    report_kind: str = "event",
    incident_type: str = "air_raid",
    is_official: bool = False,
    event_time: datetime | None = None,
) -> NormalizedIncidentCandidate:
    return NormalizedIncidentCandidate(
        record_id=record_id,
        source_id=source_id,
        title=title,
        summary="울릉군 경계경보 발령에 주민 대피",
        content_text=f"{title}\n\n울릉군 경계경보 발령에 주민 대피",
        observed_at=observed_at,
        published_at=observed_at,
        event_time=event_time or observed_at,
        is_official=is_official,
        incident_type=incident_type,
        primary_region=region,
        regions=[region] if region else [],
        keywords=["경계경보", "대피"],
        normalized_at=observed_at,
        report_kind=report_kind,
        location_role="occurred_at" if region else "none",
    )


def _seed_record(session: Session, source_id: str, dedupe: str, cand_kwargs: dict) -> int:
    rec = SourceRecord(
        source_id=source_id,
        title=cand_kwargs["title"],
        normalization_status=NormalizationStatus.NORMALIZED,
        processing_status=RecordProcessingStatus.PROCESSED,
        dedupe_key=dedupe,
        claim_generation=0,
        link_attempt_count=0,
        link_status=LinkStatus.PENDING,
    )
    session.add(rec)
    session.flush()
    cand = _candidate(rec.id, source_id, **cand_kwargs)
    rec.normalized_payload = cand.model_dump(mode="json")
    session.flush()
    return rec.id


def _add_sources(session: Session) -> None:
    for sid, official in (("src_official", True), ("src_press", False)):
        session.add(
            Source(
                id=sid,
                name=sid,
                url=f"https://example.test/{sid}",
                source_type=SourceType.RSS,
                parser_type=ParserType.RSS_ATOM,
                is_official=official,
            )
        )
    session.flush()


def _run(factory: sessionmaker[Session]):
    service = IncidentEngineService(factory, settings=Settings(environment="testing", alert_channels=["telegram_ops"]))
    return service.run_once()


@pytest.mark.postgres
def test_correction_marks_original_incident_and_creates_no_new_outbox(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        _add_sources(session)
        _seed_record(
            session, "src_official", "t19:orig",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=True),
        )
        session.commit()

    assert _run(pg_session_factory).created_count == 1
    with pg_session_factory() as session:
        outbox_before = list(session.scalars(select(AlertOutbox)).all())
        assert len(outbox_before) == 1
        sent_row_id, sent_row_status = outbox_before[0].id, outbox_before[0].status
        original_id = session.scalars(select(Incident.id)).one()

    with pg_session_factory() as session:
        _seed_record(
            session, "src_press", "t19:corr",
            dict(title="울릉 경계경보 재난문자 오류…오발령 확인", region="울릉도",
                 observed_at=T0 + timedelta(hours=3), report_kind="correction"),
        )
        session.commit()
    result = _run(pg_session_factory)
    assert result.failed_count == 0

    with pg_session_factory() as session:
        incidents = list(session.scalars(select(Incident)).all())
        assert len(incidents) == 1, "the correction must attach to the original, not open a new incident"
        inc = incidents[0]
        assert inc.id == original_id
        assert inc.corrected_at is not None
        assert "오발령" in (inc.correction_note or "")
        assert inc.report_kind == "event"
        assert len(list(session.scalars(select(IncidentSource)).all())) == 2

        outbox_after = list(session.scalars(select(AlertOutbox)).all())
        assert [o.id for o in outbox_after] == [sent_row_id], "no NEW outbox row may be created"
        assert outbox_after[0].status == sent_row_status, "already-queued/sent alerts are left untouched"

        assert list_corrected_incident_ids(session, window_hours=24 * 3650) == [original_id]
        listed, _, _ = list_incidents_paginated(session, window_hours=24 * 3650, exclude_info=False, exclude_low=False)
        row = next(i for i in listed if i["id"] == original_id)
        assert row["corrected_at"] is not None and "오발령" in row["correction_note"]


def _seed_original_and_correction(factory: sessionmaker[Session], tag: str, *, official: bool = True) -> None:
    with factory() as session:
        _add_sources(session)
        sid = "src_official" if official else "src_press"
        _seed_record(
            session, sid, f"t19:orig:{tag}",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=official),
        )
        session.commit()
    _run(factory)
    with factory() as session:
        _seed_record(
            session, "src_press", f"t19:corr:{tag}",
            dict(title="울릉 경계경보 재난문자 오류…오발령 확인", region="울릉도",
                 observed_at=T0 + timedelta(hours=2), report_kind="correction"),
        )
        session.commit()
    _run(factory)


def _seed_official_follow_up(factory: sessionmaker[Session], tag: str) -> None:
    """Official confirmation of the same alert: inside the linker window, so it merges into the same incident."""
    with factory() as session:
        _seed_record(
            session, "src_official", f"t19:followup:{tag}",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도",
                 observed_at=T0 + timedelta(hours=2, minutes=30), event_time=T0 + timedelta(minutes=30),
                 is_official=True),
        )
        session.commit()
    _run(factory)


@pytest.mark.postgres
def test_control_official_follow_up_alerts_when_no_correction_exists(pg_session_factory: sessionmaker[Session]) -> None:
    """Control for the suppression test: the very same follow-up DOES alert when nothing was corrected."""
    with pg_session_factory() as session:
        _add_sources(session)
        _seed_record(
            session, "src_press", "t19:orig:control",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=False),
        )
        session.commit()
    _run(pg_session_factory)
    with pg_session_factory() as session:
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 0  # single source -> log only (R005)
    _seed_official_follow_up(pg_session_factory, "control")

    with pg_session_factory() as session:
        assert len(list(session.scalars(select(Incident)).all())) == 1, "follow-up must merge for this control to mean anything"
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 1


@pytest.mark.postgres
def test_follow_up_merged_into_corrected_incident_cannot_alert(pg_session_factory: sessionmaker[Session]) -> None:
    _seed_original_and_correction(pg_session_factory, "merge", official=False)
    _seed_official_follow_up(pg_session_factory, "merge")

    with pg_session_factory() as session:
        incidents = list(session.scalars(select(Incident)).all())
        assert len(incidents) == 1 and incidents[0].corrected_at is not None
        assert len(list(session.scalars(select(IncidentSource)).all())) == 3
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 0, "corrected incident must stay silent"


@pytest.mark.postgres
def test_unrelated_new_alert_after_a_correction_is_still_delivered(pg_session_factory: sessionmaker[Session]) -> None:
    """A correction silences only the incident it refers to; a genuinely new alert elsewhere must still page."""
    _seed_original_and_correction(pg_session_factory, "other")
    with pg_session_factory() as session:
        _seed_record(
            session, "src_official", "t19:followup:other",
            dict(title="백령도 일대 공습경보 발령…주민 대피령", region="백령도",
                 observed_at=T0 + timedelta(hours=4), is_official=True),
        )
        session.commit()
    _run(pg_session_factory)

    with pg_session_factory() as session:
        incidents = {i.region: i for i in session.scalars(select(Incident)).all()}
        assert incidents["울릉도"].corrected_at is not None
        assert incidents["백령도"].corrected_at is None
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 2


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("correction_region", "delay_hours"),
    [("제주", 3), ("울릉도", 60), (None, 3)],  # other region / outside 48h window / no region
)
def test_correction_that_does_not_match_leaves_incident_alone(
    pg_session_factory: sessionmaker[Session], correction_region: str | None, delay_hours: int
) -> None:
    with pg_session_factory() as session:
        _add_sources(session)
        _seed_record(
            session, "src_official", "t19:orig3",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=True),
        )
        session.commit()
    _run(pg_session_factory)
    with pg_session_factory() as session:
        _seed_record(
            session, "src_press", "t19:corr3",
            dict(title="경계경보 재난문자 오류…오발령 확인", region=correction_region,
                 observed_at=T0 + timedelta(hours=delay_hours), report_kind="correction"),
        )
        session.commit()
    _run(pg_session_factory)

    with pg_session_factory() as session:
        original = session.scalars(select(Incident).where(Incident.report_kind == "event")).first()
        assert original is not None and original.corrected_at is None



# ---------------------------------------------------------------------------
# T20 Step 2: wider patterns + recheck of rows processed before the patterns existed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "title",
    [
        "잘못 보낸 '북한 항공기' 경보 문자…'전쟁 났나' 당황",  # real #2805
        "북 항공기도 영공 침범도 '오류'…울릉 문자 혼선",  # real #2692
        "울릉도 재난문자 잘못 보내 주민 혼란",
        "경보 오인 경보 해프닝에 주민들 놀라",
    ],
)
def test_t20_new_correction_wordings_are_detected(title: str) -> None:
    assert is_correction_report(title) is True
    assert classify_report_kind(title) == "correction"


@pytest.mark.parametrize(
    "title",
    [
        "친구에게 잘못 보낸 메시지에 사과",  # wrong-message wording but no alert/disaster-message context
        '울릉 경계경보 오발령 아냐…잘못 보낸 게 아니라 실제 상황',  # negated
    ],
)
def test_t20_new_wordings_do_not_flag_unrelated_or_negated_headlines(title: str) -> None:
    assert is_correction_report(title) is False


def _seed_legacy_event_incident(session: Session, *, title: str, observed_at: datetime, dedupe: str, region: str = "울릉도") -> int:
    """An incident created before the correction patterns existed: the correction report is stored as an ordinary event."""
    rec_id = _seed_record(
        session, "src_press", dedupe,
        dict(title=title, region=region, observed_at=observed_at, report_kind="event"),
    )
    rec = session.get(SourceRecord, rec_id)
    rec.body_or_summary = "울릉군 경계경보 문자가 잘못 발송됐다."
    rec.published_at = observed_at
    inc = Incident(
        representative_title=title,
        summary=title,
        incident_type="air_raid",
        region=region,
        report_kind="event",
        map_eligible=True,
        severity=SeverityLevel.HIGH,
        verification_status=VerificationStatus.UNVERIFIED,
        status=IncidentStatus.ACTIVE,
        first_observed_at=observed_at,
        last_observed_at=observed_at,
        event_time=observed_at,
    )
    session.add(inc)
    session.flush()
    session.add(IncidentSource(incident_id=inc.id, source_record_id=rec_id, link_reason="initial", linked_at=observed_at))
    session.flush()
    return inc.id


@pytest.mark.postgres
def test_recheck_corrections_links_two_real_titles_to_original_without_new_outbox(
    pg_session_factory: sessionmaker[Session],
) -> None:
    from war_alarm.db.repositories import recheck_correction_links

    with pg_session_factory() as session:
        _add_sources(session)
        _seed_record(
            session, "src_official", "t20:orig",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=True),
        )
        session.commit()
    assert _run(pg_session_factory).created_count == 1

    with pg_session_factory() as session:
        original_id = session.scalars(select(Incident.id)).one()
        outbox_rows = [(o.id, o.status) for o in session.scalars(select(AlertOutbox)).all()]
        wrong_text_id = _seed_legacy_event_incident(
            session, title="잘못 보낸 '북한 항공기' 경보 문자…'전쟁 났나' 당황",
            observed_at=T0 + timedelta(hours=3), dedupe="t20:c1",
        )
        confusion_id = _seed_legacy_event_incident(
            session, title="북 항공기도 영공 침범도 '오류'…울릉 문자 혼선",
            observed_at=T0 + timedelta(hours=4), dedupe="t20:c2",
        )
        other_region_id = _seed_legacy_event_incident(
            session, title="독도 인근 군 항공기 식별구역 진입 보도", observed_at=T0 + timedelta(hours=5),
            dedupe="t20:other", region="독도",
        )
        session.commit()

    now = T0 + timedelta(hours=6)
    # 1) Dry-run (default): the plan is computed, then rolled back by the caller.
    with pg_session_factory() as session:
        plan = recheck_correction_links(session, hours=72, apply=False, now=now)
        assert {c["incident_id"] for c in plan["correction_incidents"]} == {wrong_text_id, confusion_id}
        assert plan["newly_corrected_ids"] == [original_id]
        assert plan["by_kind"] == {"alert_misfire": [original_id], "incident_denial": []}
        assert plan["unmatched"] == []
        for item in plan["correction_incidents"]:
            assert item["target_incident_ids"] == [original_id], "corrections must not target each other or other regions"
        session.rollback()
    with pg_session_factory() as session:
        assert session.get(Incident, original_id).corrected_at is None
        assert session.get(Incident, wrong_text_id).report_kind == "event"

    # 2) Apply.
    with pg_session_factory() as session:
        recheck_correction_links(session, hours=72, apply=True, now=now)
        session.commit()
    with pg_session_factory() as session:
        original = session.get(Incident, original_id)
        assert original.corrected_at is not None
        assert "잘못 보낸" in (original.correction_note or "") or "혼선" in (original.correction_note or "")
        for cid in (wrong_text_id, confusion_id):
            row = session.get(Incident, cid)
            assert row.report_kind == "correction" and row.map_eligible is False
        other = session.get(Incident, other_region_id)
        assert other.report_kind == "event" and other.corrected_at is None
        assert [(o.id, o.status) for o in session.scalars(select(AlertOutbox)).all()] == outbox_rows
        # T21 Step 0: both reports only correct the alert TEXT, so the event keeps its marker and its alerts.
        assert original.correction_kind == "alert_misfire"
        assert original_id not in list_corrected_incident_ids(session, window_hours=24 * 3650)

    # 3) Idempotent.
    with pg_session_factory() as session:
        again = recheck_correction_links(session, hours=72, apply=True, now=now)
        assert again["newly_corrected_ids"] == [] and again["already_corrected_ids"] == [original_id]


@pytest.mark.postgres
def test_recheck_corrections_cli_wrapper_and_parser(pg_session_factory: sessionmaker[Session]) -> None:
    from war_alarm.cli import _build_parser, recheck_corrections

    args = _build_parser().parse_args(["incidents", "recheck-corrections", "--hours", "72"])
    assert args.incident_command == "recheck-corrections" and args.hours == 72 and args.apply is False
    with pg_session_factory() as session:
        _add_sources(session)
        out = recheck_corrections(session, hours=72, apply=False)
        assert out["apply"] is False and out["correction_incidents"] == []
