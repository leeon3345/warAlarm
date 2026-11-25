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
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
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

