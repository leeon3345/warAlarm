"""Offline regression tests for T14-1 deterministic false-positive safety nets and location_role gating."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.db.base import Base
from war_alarm.db.models import Incident, Source, SourceRecord
from war_alarm.db.repositories import (
    create_incident_with_link,
    link_record_to_incident,
    recalculate_map_eligibility,
)
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now
from war_alarm.engine.evaluator import RuleEvaluator
from war_alarm.engine.rules import evaluate_record_severity
from war_alarm.engine.service import build_alert_inputs
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member
from war_alarm.pipeline.normalizer import RecordNormalizer


@pytest.fixture
def sqlite_session_factory() -> sessionmaker[Session]:
    modified_cols: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


def test_korean_war_70yo_us_remains_official_dod_is_downgraded_and_excluded() -> None:
    """DoD Korean War remains ID with artillery/shelling/Pyongyang in body must stay INFO and off map."""
    now = utc_now()
    official_source = Source(
        id="us-dod-releases-rss",
        name="U.S. Department of Defense Releases",
        url="https://www.defense.gov/rss",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=True,
        is_enabled=True,
        default_region=None,
    )
    record = SimpleNamespace(
        id=10001,
        source_id="us-dod-releases-rss",
        title="Soldier Accounted For From Korean War After 70 Years",
        body_or_summary=(
            "DPAA announced that the remains of a U.S. Army soldier killed during artillery shelling "
            "near Pyongyang in November 1950 were recently identified and repatriated through Osan Air Base."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.defense.gov/News/Releases/Release/Article/10001",
    )

    cand = RecordNormalizer().normalize(record, source=official_source, now=now)
    assert cand.incident_type == "general_alert"
    assert cand.report_kind == "other"
    assert cand.location_role == "none"
    assert cand.primary_region is None
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "historical_event"

    sev, terms, _reason = evaluate_record_severity(
        cand.content_text,
        base_incident_type=cand.incident_type,
        source_id=cand.source_id,
        regions=cand.regions,
    )
    assert sev == SeverityLevel.INFO
    assert terms == []

    decision = RuleEvaluator().evaluate(
        incident_id=501,
        records=[cand],
        sources={"us-dod-releases-rss": official_source},
        now=now,
    )
    assert decision.severity == SeverityLevel.INFO
    assert decision.action == AssessmentAction.LOG_ONLY

    inc = Incident(
        id=501,
        representative_title=cand.title,
        summary=cand.summary,
        incident_type=cand.incident_type,
        region=cand.primary_region,
        report_kind=cand.report_kind,
        map_eligible=cand.map_eligible,
        map_exclusion_reason=cand.map_exclusion_reason,
    )
    alerts = build_alert_inputs(
        decision=decision,
        incident=inc,
        escalation_token=None,
        alert_channels=["discord"],
    )
    assert alerts == []


def test_korean_70yo_us_soldier_remains_article_is_excluded_and_info() -> None:
    """Korean-language 70-year-old Korean War remains article with '포격' must stay INFO and off map."""
    now = utc_now()
    record = SimpleNamespace(
        id=10002,
        source_id="kr-yonhap-nk-rss",
        title="70년 전 6·25 전쟁 당시 포격으로 숨진 미군 유해 발견…신원 확인",
        body_or_summary=(
            "(서울=연합뉴스) 국방부는 평안남도 일대에서 발굴된 6·25 전쟁 전사자 미군 유해의 "
            "신원이 70여 년 만에 확인됐다고 밝혔다."
        ),
        published_at=now - timedelta(hours=2),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200001",
    )

    cand = RecordNormalizer().normalize(record, now=now)
    assert cand.incident_type == "general_alert"
    assert cand.report_kind == "other"
    assert cand.location_role == "none"
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "historical_event"

    sev, _terms, _reason = evaluate_record_severity(
        cand.content_text,
        base_incident_type=cand.incident_type,
        source_id=cand.source_id,
        regions=cand.regions,
    )
    assert sev == SeverityLevel.INFO


def test_kim_ju_ae_skiing_with_missile_background_is_excluded_and_info() -> None:
    """Human-interest/skiing story mentioning past missile tests in body must not map or alert."""
    now = utc_now()
    record = SimpleNamespace(
        id=10003,
        source_id="kr-yonhap-nk-rss",
        title="김정은 딸 김주애, 원산 마식령 스키장서 스키 타는 모습 공개",
        body_or_summary=(
            "(서울=연합뉴스) 북한 매체가 김주애의 스키장 방문 사진을 공개했다. "
            "김주애는 앞서 화성-17형 탄도미사일 발사와 군사훈련 현장에 동행하며 존재감을 드러낸 바 있다."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200002",
    )

    cand = RecordNormalizer().normalize(record, now=now)
    assert cand.incident_type == "general_alert"
    assert cand.report_kind == "other"
    assert cand.location_role == "none"
    assert cand.primary_region is None
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "non_security_lifestyle"

    sev, _terms, _reason = evaluate_record_severity(
        cand.content_text,
        base_incident_type=cand.incident_type,
        source_id=cand.source_id,
        regions=cand.regions,
    )
    assert sev == SeverityLevel.INFO

    decision = RuleEvaluator().evaluate(
        incident_id=502,
        records=[cand],
        sources={},
        now=now,
    )
    assert decision.severity == SeverityLevel.INFO
    assert decision.action == AssessmentAction.LOG_ONLY


def test_mentioned_only_location_role_excludes_from_map_marking() -> None:
    """Region appearing only in a background/past conference sentence gets location_role='mentioned'."""
    now = utc_now()
    record = SimpleNamespace(
        id=10004,
        source_id="kr-yonhap-nk-rss",
        title="북한, 미상 발사체 발사",
        body_or_summary=(
            "(서울=연합뉴스) 합참은 북한이 오늘 오전 미상 탄도미사일을 발사했다고 밝혔다. "
            "앞서 지난달 서울에서 열린 세미나에서도 관련 위협이 논의됐다."
        ),
        published_at=now - timedelta(minutes=30),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200003",
    )

    cand = RecordNormalizer().normalize(record, now=now)
    assert cand.incident_type == "missile"
    assert cand.primary_region == "서울"
    assert cand.location_role == "mentioned"
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "mentioned_only"

    # EventClusterer also preserves mentioned_only exclusion
    cl_member = candidate_to_cluster_member(cand, severity="critical")
    clusters = EventClusterer().cluster_members([cl_member])
    assert len(clusters) == 1
    assert clusters[0].map_eligible is False
    assert clusters[0].map_exclusion_reason == "mentioned_only"


def test_genuine_current_security_events_are_not_suppressed() -> None:
    """False-negative guard: live missiles, coastal explosives, border clashes, and FPCON alerts stay active."""
    now = utc_now()

    # 1. Live missile launch even with historical war comparison and Wonsan resort phrase in body
    missile_rec = SimpleNamespace(
        id=10005,
        source_id="kr-yonhap-nk-rss",
        title="北, 평양 순안 일대서 동해상으로 탄도미사일 발사",
        body_or_summary=(
            "합참은 북한이 6·25 전쟁 이후 최대 규모의 도발을 이어가고 있으며 "
            "발사 지점은 원산 관광지구 인근이 아닌 순안 일대로 파악된다고 밝혔다."
        ),
        published_at=now - timedelta(minutes=20),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200004",
    )
    missile_cand = RecordNormalizer().normalize(missile_rec, now=now)
    assert missile_cand.incident_type == "missile"
    assert missile_cand.report_kind == "event"
    assert missile_cand.primary_region == "순안"
    assert missile_cand.location_role in ("occurred_at", "targeted")
    assert missile_cand.map_eligible is True
    assert missile_cand.map_exclusion_reason is None
    sev_m, _, _ = evaluate_record_severity(missile_cand.content_text, base_incident_type=missile_cand.incident_type)
    assert sev_m == SeverityLevel.CRITICAL

    # 2. Coastal explosive / mine discovery in Ganghwa must NOT be caught by '유해 발견'
    mine_rec = SimpleNamespace(
        id=10006,
        source_id="kr-yonhap-nk-rss",
        title="강화도 해안가 미상 폭발물 발견 수색",
        body_or_summary="해병대 2사단은 강화도 해안가에서 유실 지뢰 추정 물체가 발견되어 폭발물처리반을 투입했다.",
        published_at=now - timedelta(minutes=20),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200005",
    )
    mine_cand = RecordNormalizer().normalize(mine_rec, now=now)
    assert mine_cand.primary_region == "강화도"
    assert mine_cand.report_kind == "event"
    assert mine_cand.map_exclusion_reason != "historical_event"

    # 3. Border clash
    clash_rec = SimpleNamespace(
        id=10007,
        source_id="kr-yonhap-nk-rss",
        title="북한군 MDL 침범…군 경고사격",
        body_or_summary="합참은 강원 철원군 일대 군사분계선을 침범한 북한군에 경고사격을 실시했다고 밝혔다.",
        published_at=now - timedelta(minutes=15),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611200006",
    )
    clash_cand = RecordNormalizer().normalize(clash_rec, now=now)
    assert clash_cand.incident_type == "border_clash"
    assert clash_cand.map_eligible is True
    sev_c, _, _ = evaluate_record_severity(clash_cand.content_text, base_incident_type=clash_cand.incident_type)
    assert sev_c == SeverityLevel.CAUTION

    # 4. USFK FPCON Charlie at Osan Air Base
    fpcon_rec = SimpleNamespace(
        id=10008,
        source_id="us-indopacom-news-rss",
        title="USFK announces FPCON Charlie escalation at Osan Air Base",
        body_or_summary="Seventh Air Force raised FPCON Charlie readiness posture at Osan Air Base today.",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        event_time=None,
        url="https://www.pacom.mil/News/10008",
    )
    fpcon_cand = RecordNormalizer().normalize(fpcon_rec, now=now)
    assert fpcon_cand.incident_type == "force_protection"
    assert fpcon_cand.primary_region == "오산 공군기지"
    assert fpcon_cand.location_role in ("occurred_at", "targeted")
    assert fpcon_cand.map_eligible is True
    sev_f, _, _ = evaluate_record_severity(fpcon_cand.content_text, base_incident_type=fpcon_cand.incident_type)
    assert sev_f == SeverityLevel.HIGH


def test_recalculate_map_eligibility_scrubs_legacy_false_positives(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Legacy polluted incidents (Korean War remains, Kim Ju-ae skiing, mentioned-only) become map_eligible=False."""
    now = utc_now()
    with sqlite_session_factory() as session:
        inc_remains = Incident(
            representative_title="70년 전 6·25 전쟁 당시 포격으로 숨진 미군 유해 발견…신원 확인",
            summary="평안남도 일대에서 유해 발굴 후 신원 확인.",
            incident_type="missile",
            region="평안남도",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        inc_ski = Incident(
            representative_title="김정은 딸 김주애, 원산 마식령 스키장서 스키 타는 모습 공개",
            summary="앞서 화성-17형 탄도미사일 발사 현장에 동행했던 김주애가 스키장을 찾았다.",
            incident_type="missile",
            region="원산",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        inc_valid = Incident(
            representative_title="북한, 평양 순안 일대에서 동해상으로 탄도미사일 발사",
            summary="합참은 순안 일대에서 발사된 탄도미사일을 포착했다.",
            incident_type="missile",
            region="순안",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add_all([inc_remains, inc_ski, inc_valid])
        session.commit()

        stats = recalculate_map_eligibility(session)
        session.commit()

        assert stats == {"total": 3, "map_eligible": 1, "map_excluded": 2}
        assert inc_remains.map_eligible is False
        assert inc_remains.map_exclusion_reason == "historical_event"
        assert inc_remains.report_kind == "other"
        assert inc_ski.map_eligible is False
        assert inc_ski.map_exclusion_reason == "non_security_lifestyle"
        assert inc_ski.report_kind == "other"
        assert inc_valid.map_eligible is True
        assert inc_valid.map_exclusion_reason is None


def test_candidate_ai_classification_validator_handles_mentioned_and_non_risk() -> None:
    """NormalizedIncidentCandidate validator derives map_eligible from location_role and ai_classification."""
    now = utc_now()
    cand_mentioned = NormalizedIncidentCandidate(
        record_id=20001,
        source_id="kr-yonhap-nk-rss",
        title="북한 미상 발사체 발사",
        content_text="북한 미상 발사체 발사",
        observed_at=now,
        incident_type="missile",
        primary_region="서울",
        location_role="mentioned",
    )
    assert cand_mentioned.map_eligible is False
    assert cand_mentioned.map_exclusion_reason == "mentioned_only"

    cand_ai_hist = NormalizedIncidentCandidate(
        record_id=20002,
        source_id="us-dod-releases-rss",
        title="Korean War soldier remains",
        content_text="Korean War soldier remains",
        observed_at=now,
        incident_type="missile",
        primary_region="평양",
        location_role="occurred_at",
        ai_classification={"is_active_risk": False, "exclude_reason": "historical_event"},
    )
    assert cand_ai_hist.map_eligible is False
    assert cand_ai_hist.map_exclusion_reason == "ai_excluded_historical"


def _seed_source_and_records(session: Session, count: int) -> list[SourceRecord]:
    now = utc_now()
    src = Source(
        id="kr-yonhap-nk-rss",
        name="Yonhap NK",
        url="https://www.yna.co.kr/rss",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        poll_interval_seconds=180,
        is_enabled=True,
        is_official=False,
        created_at=now,
    )
    session.add(src)
    records: list[SourceRecord] = []
    for idx in range(count):
        rec = SourceRecord(
            source_id="kr-yonhap-nk-rss",
            external_id=f"EXT-{idx}",
            url=f"https://www.yna.co.kr/view/{idx}",
            title=f"Sample record {idx}",
            body_or_summary=f"Body {idx}",
            published_at=now,
            observed_at=now,
            dedupe_key=f"dedupe-fp-{idx}",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(rec)
        records.append(rec)
    session.flush()
    return records


def test_link_record_to_incident_does_not_demote_eligible_incident_on_mentioned_followup(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Linking a location_role='mentioned' candidate must never demote an already map-eligible incident."""
    now = utc_now()
    with sqlite_session_factory() as session:
        rec1, rec2, rec3 = _seed_source_and_records(session, 3)

        cand_occurred = NormalizedIncidentCandidate(
            record_id=rec1.id,
            source_id="kr-yonhap-nk-rss",
            title="북, 평양 순안 일대서 탄도미사일 발사",
            content_text="북, 평양 순안 일대서 탄도미사일 발사",
            published_at=now - timedelta(minutes=10),
            observed_at=now - timedelta(minutes=9),
            incident_type="missile",
            primary_region="순안",
            location_role="occurred_at",
            report_kind="event",
        )
        rec1.normalized_payload = cand_occurred.model_dump(mode="json")
        inc, _ = create_incident_with_link(
            session,
            candidate=cand_occurred,
            link_reason="initial",
            source_record_id=rec1.id,
            now=now,
        )
        assert inc.map_eligible is True
        assert inc.region == "순안"

        cand_mentioned = NormalizedIncidentCandidate(
            record_id=rec2.id,
            source_id="kr-yonhap-nk-rss",
            title="북한 미사일 발사…앞서 서울 세미나서도 경고",
            content_text="북한 미사일 발사…앞서 서울 세미나서도 경고",
            published_at=now - timedelta(minutes=5),
            observed_at=now - timedelta(minutes=4),
            incident_type="missile",
            primary_region="서울",
            location_role="mentioned",
            report_kind="event",
        )
        assert cand_mentioned.map_exclusion_reason == "mentioned_only"
        rec2.normalized_payload = cand_mentioned.model_dump(mode="json")

        link_record_to_incident(
            session,
            incident_id=inc.id,
            candidate=cand_mentioned,
            link_reason="title_similarity",
            source_record_id=rec2.id,
            now=now,
        )
        assert inc.map_eligible is True
        assert inc.map_exclusion_reason is None
        assert inc.region == "순안"

        # Legacy incident case: map_eligible=True, region set, prior SourceRecord has normalized_payload=None
        inc_legacy = Incident(
            representative_title="오산 기지 긴급 상황",
            incident_type="force_protection",
            region="평택",
            report_kind="event",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(inc_legacy)
        session.flush()

        link_record_to_incident(
            session,
            incident_id=inc_legacy.id,
            candidate=cand_mentioned,
            link_reason="title_similarity",
            source_record_id=rec3.id,
            now=now,
        )
        assert inc_legacy.map_eligible is True
        assert inc_legacy.map_exclusion_reason is None
        assert inc_legacy.region == "평택"


def test_link_record_to_incident_upgrades_mentioned_only_and_guards_unlocated(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Reverse arrival upgrades mentioned_only -> map_eligible; mentioned-only candidate cannot pollute unlocated."""
    now = utc_now()
    with sqlite_session_factory() as session:
        rec1, rec2, rec3, rec4 = _seed_source_and_records(session, 4)

        cand_mentioned = NormalizedIncidentCandidate(
            record_id=rec1.id,
            source_id="kr-yonhap-nk-rss",
            title="북한 미상 발사체 발사",
            content_text="북한 미상 발사체 발사…서울 세미나서도 논의",
            published_at=now - timedelta(minutes=10),
            observed_at=now - timedelta(minutes=9),
            incident_type="missile",
            primary_region="서울",
            location_role="mentioned",
            report_kind="event",
        )
        rec1.normalized_payload = cand_mentioned.model_dump(mode="json")
        inc, _ = create_incident_with_link(
            session,
            candidate=cand_mentioned,
            link_reason="initial",
            source_record_id=rec1.id,
            now=now,
        )
        assert inc.map_eligible is False
        assert inc.map_exclusion_reason == "mentioned_only"

        cand_occurred = NormalizedIncidentCandidate(
            record_id=rec2.id,
            source_id="kr-yonhap-nk-rss",
            title="합참, 평양 순안 일대 발사 확인",
            content_text="합참은 평양 순안 일대에서 탄도미사일이 발사됐다고 밝혔다.",
            published_at=now - timedelta(minutes=5),
            observed_at=now - timedelta(minutes=4),
            incident_type="missile",
            primary_region="순안",
            location_role="occurred_at",
            report_kind="event",
        )
        rec2.normalized_payload = cand_occurred.model_dump(mode="json")
        link_record_to_incident(
            session,
            incident_id=inc.id,
            candidate=cand_occurred,
            link_reason="title_similarity",
            source_record_id=rec2.id,
            now=now,
        )
        assert inc.map_eligible is True
        assert inc.map_exclusion_reason is None
        assert inc.region == "순안"

        # Unlocated incident + mentioned-only candidate -> remains unlocated without region pollution
        cand_unlocated = NormalizedIncidentCandidate(
            record_id=rec3.id,
            source_id="kr-yonhap-nk-rss",
            title="미상 발사체 발사 속보",
            content_text="미상 발사체 발사 속보",
            published_at=now - timedelta(minutes=3),
            observed_at=now - timedelta(minutes=2),
            incident_type="missile",
            primary_region=None,
            location_role="none",
            report_kind="event",
        )
        rec3.normalized_payload = cand_unlocated.model_dump(mode="json")
        inc_unloc, _ = create_incident_with_link(
            session,
            candidate=cand_unlocated,
            link_reason="initial",
            source_record_id=rec3.id,
            now=now,
        )
        assert inc_unloc.map_eligible is False
        assert inc_unloc.map_exclusion_reason == "location_unknown"

        cand_mentioned_followup = NormalizedIncidentCandidate(
            record_id=rec4.id,
            source_id="kr-yonhap-nk-rss",
            title="미상 발사체 발사…서울 세미나 언급",
            content_text="미상 발사체 발사…서울 세미나 언급",
            published_at=now - timedelta(minutes=1),
            observed_at=now,
            incident_type="missile",
            primary_region="서울",
            location_role="mentioned",
            report_kind="event",
        )
        rec4.normalized_payload = cand_mentioned_followup.model_dump(mode="json")
        link_record_to_incident(
            session,
            incident_id=inc_unloc.id,
            candidate=cand_mentioned_followup,
            link_reason="title_similarity",
            source_record_id=rec4.id,
            now=now,
        )
        assert inc_unloc.region is None
        assert inc_unloc.map_eligible is False
        assert inc_unloc.map_exclusion_reason == "location_unknown"


def test_post_incident_prosecution_and_trial_followups_excluded_from_map_and_alerts(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Retrospective indictment/trial follow-ups on past disasters must be excluded even if published today."""
    from war_alarm.pipeline.classifier import should_classify_candidate

    now = utc_now()
    news_source = Source(
        id="kr-yna-society-rss",
        name="연합뉴스 (사회·재난·기상특보)",
        url="https://www.yna.co.kr/rss/society.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
        default_region=None,
    )
    indictment_cases = [
        (
            20001,
            "안전공업 화재 책임자 무더기 기소…\"안전불감증이 부른 인재\"",
            "70여명의 사상자가 발생한 대전 안전공업 화재 참사의 책임자들이 무더기로 재판에 넘겨졌다.",
        ),
        (
            20002,
            "'72명 사상' 안전공업 손주환 대표 등 12명·법인 기소",
            "검찰은 지난 3월 대전에서 발생한 대형 화재 참사 관련 책임자들을 불구속 기소했다.",
        ),
        (
            20003,
            "\"안전불감증이 부른 인재\"…72명 사상 참사 경영진 법정행",
            "70여명의 사상자가 발생한 대전 안전공업 화재 참사의 책임자들이 무더기로 재판에 넘겨졌다.",
        ),
        (
            20004,
            "Plant executives indicted over March factory fire disaster",
            "Prosecutors charged 12 safety managers months after the fatal Daejeon industrial plant fire.",
        ),
    ]

    normalizer = RecordNormalizer()
    for rec_id, title, body in indictment_cases:
        record = SimpleNamespace(
            id=rec_id,
            source_id="kr-yna-society-rss",
            title=title,
            body_or_summary=body,
            published_at=now - timedelta(minutes=15),
            observed_at=now,
            event_time=None,
            url=f"https://www.yna.co.kr/view/AKR{rec_id}",
        )
        cand = normalizer.normalize(record, source=news_source, now=now)
        assert cand.incident_type == "general_alert"
        assert cand.report_kind == "other"
        assert cand.location_role == "none"
        assert cand.primary_region is None
        assert cand.map_eligible is False
        assert cand.map_exclusion_reason == "historical_event"
        assert should_classify_candidate(cand) is False

        sev, terms, _ = evaluate_record_severity(
            cand.content_text,
            base_incident_type=cand.incident_type,
            source_id=cand.source_id,
            regions=cand.regions,
        )
        assert sev == SeverityLevel.INFO
        assert terms == []

        decision = RuleEvaluator().evaluate(
            incident_id=rec_id,
            records=[cand],
            sources={"kr-yna-society-rss": news_source},
            now=now,
        )
        assert decision.severity == SeverityLevel.INFO
        assert decision.action == AssessmentAction.LOG_ONLY

    # Live active crisis guard: an actual breaking response-level fire today must still stay eligible
    live_fire = SimpleNamespace(
        id=20005,
        source_id="kr-yna-society-rss",
        title="기소 하루 만에 대전 안전공업 공장서 또 화재 대응 2단계 발령",
        body_or_summary="소방당국은 대전 대덕구 공장 화재 현장에 대응 2단계를 발령하고 진화 작업을 벌이고 있다.",
        published_at=now - timedelta(minutes=5),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR20005",
    )
    live_cand = normalizer.normalize(live_fire, source=news_source, now=now)
    assert live_cand.incident_type == "major_fire"
    assert live_cand.primary_region == "대전"
    assert live_cand.map_eligible is True
    assert live_cand.map_exclusion_reason is None

    # Recalculation on an existing DB incident demotes previously ingested indictment records off the map
    with sqlite_session_factory() as session:
        session.add(news_source)
        session.flush()
        db_rec = SourceRecord(
            source_id="kr-yna-society-rss",
            external_id="indictment-db-1",
            url="https://www.yna.co.kr/view/AKR20261123149700063",
            title="안전공업 화재 책임자 무더기 기소…\"안전불감증이 부른 인재\"",
            body_or_summary="70여명의 사상자가 발생한 대전 안전공업 화재 참사의 책임자들이 무더기로 재판에 넘겨졌다.",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
            event_time=now - timedelta(minutes=10),
            dedupe_key="indictment-db-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={
                "incident_type": "major_fire",
                "primary_region": "대전",
                "location_role": "occurred_at",
                "report_kind": "event",
                "map_eligible": True,
            },
        )
        session.add(db_rec)
        session.flush()
        stale_cand = NormalizedIncidentCandidate(
            record_id=db_rec.id,
            source_id="kr-yna-society-rss",
            title=db_rec.title,
            summary=db_rec.body_or_summary,
            content_text=f"{db_rec.title}\n\n{db_rec.body_or_summary}",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
            event_time=now - timedelta(minutes=10),
            incident_type="major_fire",
            primary_region="대전",
            regions=["대전"],
            location_role="occurred_at",
            report_kind="event",
            map_eligible=True,
        )
        inc_existing, _ = create_incident_with_link(
            session,
            candidate=stale_cand,
            link_reason="initial",
            source_record_id=db_rec.id,
            now=now,
        )
        assert inc_existing.map_eligible is True

        summary = recalculate_map_eligibility(session)
        assert summary["map_excluded"] >= 1
        session.refresh(inc_existing)
        assert inc_existing.map_eligible is False
        assert inc_existing.map_exclusion_reason == "historical_event"
        assert inc_existing.report_kind == "other"


def test_police_patrol_siren_csat_escort_is_not_air_raid_or_high() -> None:
    """Patrol car sirens in civic human-interest stories must not trigger 'air_raid' / HIGH."""
    now = utc_now()
    rec = SimpleNamespace(
        id=10999,
        source_id="kr-donga-national-rss",
        title="1시간 거리를 17분만에…“경찰관님은 제 은인” 손편지 쓴 삼수생",
        body_or_summary=(
            "2027학년도 대학수학능력시험(수능) 당일 지각 위기에 처했던 삼수생이 경찰의 도움으로 제시간에 시험장에 도착한 사연이 뒤늦게 알려졌다. "
            "경찰관 2명은 수험생을 순찰차에 태우고 사이렌과 경광등을 켠 채 서울 신촌지구대에서 시험장으로 향했다."
        ),
        published_at=now - timedelta(minutes=15),
        observed_at=now,
        event_time=None,
        url="https://www.donga.com/news/Society/article/all/20261123/135074915/2",
    )
    cand = RecordNormalizer().normalize(rec, now=now)
    assert cand.incident_type != "air_raid"
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "non_security_lifestyle"
    sev, _, _ = evaluate_record_severity(cand.content_text, base_incident_type=cand.incident_type)
    assert sev == SeverityLevel.INFO

    # Genuine civil defense / air raid siren remains 'air_raid'
    real_siren = SimpleNamespace(
        id=11000,
        source_id="kr-yonhap-nk-rss",
        title="서울 전역 민방위 공습 사이렌 울려",
        body_or_summary="합참은 오늘 오전 미상 발사체 포착 직후 서울 전역에 공습 사이렌과 경계경보가 발령됐다고 밝혔다.",
        published_at=now - timedelta(minutes=5),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR20261123999999",
    )
    real_cand = RecordNormalizer().normalize(real_siren, now=now)
    assert real_cand.incident_type == "air_raid"
    assert real_cand.map_eligible is True


def test_t18_golden_benchmark_34_false_positive_and_false_negative_cases() -> None:
    """T18 Golden Benchmark (34 real-world cases): 0 false positives on metaphors/leaks/gossip, 0 false negatives on cyber/breaches/crises, and >=70% LLM pre-filter savings."""
    from war_alarm.pipeline.classifier import classify_candidate_priority, should_classify_candidate

    now = utc_now()
    normalizer = RecordNormalizer()

    # 18 False-Positive (Non-Risk / Metaphor / Political Leak / Past Trial / Gossip) benchmark articles
    false_positive_cases: list[tuple[int, str, str, str]] = [
        (
            1308,
            "kr-donga-national-rss",
            "1시간 거리를 17분만에…“경찰관님은 제 은인” 손편지 쓴 삼수생",
            "수능 당일 지각 위기에 처한 삼수생을 경찰관 2명이 순찰차에 태우고 사이렌과 경광등을 켠 채 시험장까지 호송했다.",
        ),
        (
            1309,
            "kr-yonhap-society-rss",
            "공습 방불케 한 수능 아침…수험생 태운 순찰차 사이렌 울리며 질주",
            "지구대 경찰관들이 수험표를 두고 온 재수생을 순찰차로 긴급 수송해 감사의 뜻을 전했다.",
        ),
        (
            1401,
            "kr-yonhap-culture-rss",
            "맥컬리 컬킨, '나 홀로 집에' 이후 할리우드 배우 근황 공개",
            "할리우드 배우 맥컬리 컬킨이 가족과 함께한 기념사진과 근황을 전해 팬들의 관심을 모았다.",
        ),
        (
            1402,
            "kr-yonhap-politics-rss",
            "여야 공천 문건 유출 파문…당원 명부 유출 의혹 놓고 정면충돌",
            "총선을 앞두고 정당 내부 공천 문건 유출 논란이 불거지며 당권 주자 간 공방이 격화됐다.",
        ),
        (
            1403,
            "kr-yonhap-society-rss",
            "검찰, 군사기밀 유출 혐의 전직 장교 구속 기소",
            "검찰은 군사기밀을 외부에 넘긴 혐의로 전직 영관급 장교를 구속 기소하고 재판에 넘겼다.",
        ),
        (
            1404,
            "kr-yonhap-society-rss",
            "수능 모의고사 답안지 유출 학원 강사·교사 무더기 기소",
            "내신 시험문제 유출과 모의고사 답안지 유출 혐의로 입건된 강사들이 재판에 넘겨졌다.",
        ),
        (
            1405,
            "kr-yonhap-culture-rss",
            "넷플릭스 기대작 대본·스포일러 유출에 제작진 강력 대응",
            "새 드라마 시리즈 개봉을 앞두고 대본 유출과 신곡 음원 유출 피해가 잇따르고 있다.",
        ),
        (
            1406,
            "kr-yonhap-society-rss",
            "안전공업 화재 책임자 무더기 기소…\"안전불감증이 부른 인재\"",
            "70여명의 사상자가 발생한 대전 안전공업 화재 참사의 책임자들이 무더기로 재판에 넘겨졌다.",
        ),
        (
            1407,
            "kr-yonhap-politics-rss",
            "여야 대표 회동서 '핵폭탄급 발언'…정치권 포격 설전",
            "여야 원내대표가 본회의를 앞두고 핵폭탄급 발언을 주고받으며 정치권 포격 공방을 벌였다.",
        ),
        (
            1408,
            "kr-yonhap-sports-rss",
            "프로축구 손흥민, 미사일 슈팅으로 결승골…프리미어리그 멀티골 폭발",
            "손흥민이 후반 대포알 슈팅과 미사일 슈팅을 잇달아 터뜨리며 팀 승리를 이끌었다.",
        ),
        (
            1409,
            "kr-yonhap-economy-rss",
            "알리·테무 초저가 물량 공습에 국내 유통가 할인 공습 맞불",
            "중국산 이커머스의 저가 공습이 거세지자 백화점과 대형마트가 폭탄 세일로 맞대응에 나섰다.",
        ),
        (
            1410,
            "kr-yonhap-culture-rss",
            "주말 드라마 시청률 폭발…배우 케미 폭발에 인기 급상승",
            "첫 방송부터 웃음 폭발과 감성 폭발 호평을 받은 새 예능·드라마가 시청률 1위를 기록했다.",
        ),
        (
            1411,
            "kr-yonhap-economy-rss",
            "장바구니 물가 폭등·전셋값 급등에 서민 가계 시름",
            "사과값 급등과 채소값 급등으로 밥상 물가 폭등세가 이어지고 있다.",
        ),
        (
            1412,
            "kr-yonhap-sports-rss",
            "프로야구 잠수함 투수, 9이닝 무실점 완봉승 쾌투",
            "KBO 리그 언더핸드 잠수함 투수가 삼진 10개를 잡아내며 완봉승을 거뒀다.",
        ),
        (
            1413,
            "kr-yonhap-economy-rss",
            "이커머스 로켓 배송 권역 확대…견본주택 아파트 분양 시장 침투",
            "유통업계가 로켓 배송 물류망을 넓히며 지방 아파트 분양 단지와 시장 침투에 속도를 내고 있다.",
        ),
        (
            1414,
            "kr-yonhap-economy-rss",
            "조세 피난처 악용 역외 탈세 적발…징벌적 세금 폭탄 예고",
            "국세청이 조세 피난처를 통한 탈세 혐의자들에게 과징금 폭탄을 부과하고 검찰에 고발했다.",
        ),
        (
            1415,
            "kr-yonhap-health-rss",
            "가임기 여성 월경통·월경불순 방치 금물…전문의 건강 조언",
            "심한 월경통과 월경주기의 변화는 자궁 질환 신호일 수 있어 조기 진료가 필요하다.",
        ),
        (
            1416,
            "kr-yonhap-society-rss",
            "70년 전 6·25 전쟁 당시 포격 전사자 유해 발굴 추모제 엄수",
            "강원 철원 일대에서 발굴된 6·25 전사자 유해 봉환식과 추모제가 엄수됐다.",
        ),
    ]

    skipped_by_prefilter = 0
    for rec_id, src_id, title, body in false_positive_cases:
        rec = SimpleNamespace(
            id=rec_id,
            source_id=src_id,
            title=title,
            body_or_summary=body,
            published_at=now - timedelta(minutes=20),
            observed_at=now,
            event_time=None,
            url=f"https://example.org/fp/{rec_id}",
        )
        cand = normalizer.normalize(rec, now=now)
        assert cand.incident_type == "general_alert", f"FP case {rec_id} ({title}) misclassified as {cand.incident_type}"
        assert cand.map_eligible is False, f"FP case {rec_id} ({title}) leaked to map"
        sev, _, _ = evaluate_record_severity(
            cand.content_text,
            base_incident_type=cand.incident_type,
            source_id=cand.source_id,
            regions=cand.regions,
        )
        assert sev == SeverityLevel.INFO, f"FP case {rec_id} ({title}) escalated to {sev}"
        if not should_classify_candidate(cand):
            skipped_by_prefilter += 1

    # Verify >= 70% free LLM quota savings on non-security / false-positive items (in fact 100% here)
    savings_ratio = skipped_by_prefilter / len(false_positive_cases)
    assert savings_ratio >= 0.70, f"Pre-filter savings ratio {savings_ratio:.2%} < 70%"
    assert skipped_by_prefilter == len(false_positive_cases)

    # 16 False-Negative / True-Positive (Cyber Data Breaches + 14-Category Active Crises) benchmark articles
    true_positive_cases: list[tuple[int, str, str, str, str, set[SeverityLevel]]] = [
        (
            1388,
            "kr-yonhap-economy-rss",
            "[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출",
            "삼성증권 전산 서버가 해킹 공격을 받아 고객 8241명의 개인정보 유출 사고가 발생했다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1743,
            "kr-yonhap-society-rss",
            "개보위, '150만명 정보 유출' 한전 현장조사 착수",
            "개인정보보호위원회가 150만명 규모의 고객 정보 유출 사고가 발생한 한국전력에 대해 긴급 현장조사에 착수했다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1744,
            "kr-yonhap-nk-rss",
            "\"北해킹조직 AI 활용 일상화…사이버공격 역량 커질 것\"",
            "국가정보원과 보안 전문가들은 북한 해킹조직이 생성형 AI를 활용해 사이버공격 역량을 고도화하고 있다고 경고했다.",
            "cyber_attack",
            {SeverityLevel.CAUTION, SeverityLevel.HIGH},
        ),
        (
            1745,
            "kr-yonhap-nk-rss",
            "북한 해킹조직 라자루스, 국내 방산·금융기관 서버 해킹 침투 포착",
            "라자루스와 김수키 등 북한 해킹조직이 국내 방산업체와 금융기관 내부망에 악성코드를 심어 침투한 정황이 포착됐다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1746,
            "kr-yonhap-economy-rss",
            "대형 이커머스 해킹 침해사고로 고객 개인정보 10만명 유출",
            "온라인 쇼핑몰 서버 해킹 침해사고로 회원 10만명의 이름과 연락처 등 고객정보 유출이 확인됐다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1747,
            "kr-yonhap-society-rss",
            "정부 행정전산망 시스템 마비로 전국 민원 서비스 장애",
            "행정전산망 서버 마비와 전산 마비로 인해 정부24 등 주요 공공 민원 발급이 중단됐다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1748,
            "kr-yonhap-economy-rss",
            "가상자산 거래소 계정 탈취 및 암호화폐 탈취 보안 사고 발생",
            "해커가 제로데이 취약점을 악용해 가상자산 거래소 계정 탈취와 데이터 유출을 감행했다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1749,
            "kr-yonhap-society-rss",
            "국내 주요 통신사 디도스 공격 발생…전산망 장애 긴급 복구",
            "대규모 디도스 공격으로 통신사 유선 인터넷망에 전산망 장애가 발생했다.",
            "cyber_attack",
            {SeverityLevel.HIGH},
        ),
        (
            1801,
            "kr-yonhap-nk-rss",
            "합참 \"북한, 평양 순안 일대서 동해상으로 탄도미사일 발사\"",
            "합동참모본부는 북한이 오늘 오전 평양 순안 일대에서 동해상으로 단거리 탄도미사일을 발사했다고 밝혔다.",
            "missile",
            {SeverityLevel.CRITICAL},
        ),
        (
            1802,
            "kr-mois-press-rss",
            "인천 백령도·연평도 일대 공습경보 발령…민방위 사이렌 울려 주민 대피령",
            "서해5도 백령도와 연평도 전역에 공습경보와 공습 사이렌이 울리고 주민 대피령이 내려졌다.",
            "air_raid",
            {SeverityLevel.CRITICAL},
        ),
        (
            1803,
            "kr-yonhap-nk-rss",
            "북한, 평북 동창리 서해위성발사장서 군사정찰위성 발사 강행",
            "합참은 북한이 철산군 동창리 일대에서 정찰위성 발사를 감행했다고 발표했다.",
            "satellite_launch",
            {SeverityLevel.CAUTION, SeverityLevel.HIGH, SeverityLevel.CRITICAL},
        ),
        (
            1804,
            "kr-yonhap-nk-rss",
            "강원 철원군 군사분계선(MDL) 북한군 침범…군 경고사격 실시",
            "강원 철원 일대 MDL을 침범한 북한군을 향해 우리 군이 경고사격을 실시했다.",
            "border_clash",
            {SeverityLevel.CAUTION, SeverityLevel.HIGH},
        ),
        (
            1805,
            "kr-yonhap-nk-rss",
            "북한 길주군 풍계리 핵실험장서 7차 핵실험 감행 포착",
            "기상청과 합참은 함북 풍계리 핵실험장 일대에서 핵실험으로 인한 인공지진을 감지했다.",
            "nuclear_cbrn",
            {SeverityLevel.CRITICAL},
        ),
        (
            1806,
            "kr-mois-press-rss",
            "경북 의성군 대형 산불 확산…산불 대응 2단계 발령 및 주민 대피",
            "산림당국은 경북 의성 산불 현장에 산불 대응 2단계를 발령하고 인근 마을 주민 대피령을 내렸다.",
            "major_fire",
            {SeverityLevel.HIGH, SeverityLevel.CRITICAL},
        ),
        (
            1807,
            "kr-kdca-press-rss",
            "질병관리청, 부산항 입항 선박서 콜레라 환자 확인…감염병 경보 발령",
            "부산 검역 관리지역에서 콜레라 환자가 확인돼 출입국 검역 강화와 감염병 경보가 발령됐다.",
            "disease_outbreak",
            {SeverityLevel.CAUTION, SeverityLevel.HIGH},
        ),
        (
            1808,
            "kr-yonhap-economy-rss",
            "호르무즈 해협 봉쇄 위기에 국제 유가 급등…증시 서킷브레이커 발동",
            "호르무즈 봉쇄 우려로 유가 급등과 금융시장 충격이 발생하며 서킷브레이커 발동 조치가 내려졌다.",
            "market_shock",
            {SeverityLevel.CAUTION, SeverityLevel.HIGH},
        ),
    ]

    for rec_id, src_id, title, body, expected_type, expected_severities in true_positive_cases:
        rec = SimpleNamespace(
            id=rec_id,
            source_id=src_id,
            title=title,
            body_or_summary=body,
            published_at=now - timedelta(minutes=10),
            observed_at=now,
            event_time=None,
            url=f"https://example.org/tp/{rec_id}",
        )
        cand = normalizer.normalize(rec, now=now)
        assert cand.incident_type == expected_type, f"TP case {rec_id} ({title}) got {cand.incident_type}, expected {expected_type}"
        sev, _, _ = evaluate_record_severity(
            cand.content_text,
            base_incident_type=cand.incident_type,
            source_id=cand.source_id,
            regions=cand.regions,
        )
        assert sev in expected_severities, f"TP case {rec_id} ({title}) got severity {sev}, expected one of {expected_severities}"
        assert should_classify_candidate(cand) is True
        assert classify_candidate_priority(cand) in (1, 2)


def test_t18_mois_admin_month_homonyms_and_inline_promo_exclusions() -> None:
    """Verify MOIS tax/award/training notices, '2~3 월경', region homonyms ('대전환', '~해주다'), and inline ALL-CAPS promos never leak to map."""
    normalizer = RecordNormalizer(max_article_age_hours=72)
    now = utc_now()

    admin_fp_cases = [
        (
            1901,
            "kr-mois-press-rss",
            "지방세, 지방행정제재·부과금 고액·상습 체납자 명단 공개",
            "행정안전부는 서울 등 전국 지방정부와 함께 고액·상습 체납자 13,697명의 명단을 공개한다. 지방세심의위원회의 심의를 거쳐 2~3 월경 사전 안내를 실시했으며 6개월간 소명 기간을 부여했다.",
        ),
        (
            1902,
            "kr-mois-press-rss",
            "여름철 재난 선제적 대응, 지방세 체납액 감소, 주민등록증 진위확인 서비스 확대 등 특별성과 포상",
            "행정안전부는 정부세종청사에서 특별성과 포상금을 수여했다. 풍수해에 대비해 주민대피지원단을 확대하고 체납관리단을 운영했다.",
        ),
        (
            1903,
            "kr-mois-press-rss",
            "‘수험생 안전 최우선’, 수능 대비 대설·한파 대응체계 총력 가동",
            "행정안전부는 관계기관 대책회의를 열어 기관별 대응태세를 최종 점검하고 11월 17일 경북 상주 규모 3.6 지진 발생에 따른 수능시험장 긴급 점검을 실시했다.",
        ),
        (
            1904,
            "kr-mois-press-rss",
            "지역자율방재단, 겨울철 대비 역량 강화 교육 실시",
            "행정안전부는 대전 KT 인재개발원에서 직무교육을 실시했다. 드론 활용과 올여름 경남 거제에서 호우로 대피가 어려운 주민을 지원한 사례를 공유했다.",
        ),
        (
            1905,
            "kr-mois-press-rss",
            "수능시험일 위급재난문자가 발송됩니다.",
            "교육부와 행정안전부는 대학수학능력시험일 AI를 활용한 부정행위를 예방·적발하기 위해 전국에 위급재난문자를 발송한다. (TEST ALERT) 공습이나 대피 상황이 아닌 시험 안내입니다.",
        ),
    ]

    for rec_id, src_id, title, body in admin_fp_cases:
        rec = SimpleNamespace(
            id=rec_id,
            source_id=src_id,
            title=title,
            body_or_summary=body,
            published_at=now - timedelta(hours=1),
            observed_at=now,
            event_time=None,
            url=f"https://www.mois.go.kr/test/{rec_id}",
        )
        cand = normalizer.normalize(rec, now=now)
        assert cand.incident_type == "general_alert", f"Case {rec_id} ({title}) got {cand.incident_type}"
        assert cand.map_eligible is False, f"Case {rec_id} ({title}) leaked to map!"
        sev, _, _ = evaluate_record_severity(
            cand.content_text,
            base_incident_type=cand.incident_type,
            source_id=cand.source_id,
            regions=cand.regions,
        )
        assert sev == SeverityLevel.INFO, f"Case {rec_id} ({title}) got severity {sev}"

    # Region homonyms: 'AI 대전환' / '휴대전화' must not match '대전', and '해결해주고' must not match '해주'
    homonym_rec = SimpleNamespace(
        id=1906,
        source_id="kr-mois-press-rss",
        title="모두의 성장으로 AI 대전환을 위해 전 부처 역량 결집",
        body_or_summary="휴대전화 번호로 국민의 일상 속 불편을 해결해주고 이천만 원 예산 정책에 반영해주기 위해 회의를 개최했다.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.mois.go.kr/test/1906",
    )
    homonym_cand = normalizer.normalize(homonym_rec, now=now)
    assert "대전" not in homonym_cand.regions
    assert "해주" not in homonym_cand.regions
    assert "이천" not in homonym_cand.regions

    # Fox News inline ALL-CAPS related-article promo banner must be stripped so Libya ship strike does not map to Pyongyang
    libya_rec = SimpleNamespace(
        id=1907,
        source_id="intl-foxnews-world-rss",
        title="Russian warship sinks off Libya as suspected Ukrainian strikes take war beyond Black Sea",
        body_or_summary=(
            "A Russian warship capsized and sank Sunday after suspected Ukrainian sea drones struck a naval base in eastern Libya. "
            "RUSSIA DEPLOYS NORTH KOREAN MISSILE UNIT TO UKRAINE; MOSCOW-PYONGYANG AXIS DEEPENS: REPORT "
            "Hamad also called for an investigation into the possible presence of Ukrainian military experts in Libya."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.foxnews.com/world/libya-warship",
    )
    libya_cand = normalizer.normalize(libya_rec, now=now)
    assert libya_cand.primary_region != "평양"
    assert "평양" not in libya_cand.regions
    libya_sev, _, _ = evaluate_record_severity(
        libya_cand.content_text,
        base_incident_type=libya_cand.incident_type,
        source_id=libya_cand.source_id,
        regions=libya_cand.regions,
    )
    assert libya_sev == SeverityLevel.INFO

    # Sentence-level inspection: body-only '드론' / '대피' in non-crisis sentences or past arrest feature stories
    profiler_rec = SimpleNamespace(
        id=1908,
        source_id="kr-donga-national-rss",
        title="“해킹 뒤에 AI 있어… 직접 만든 AI로 잡았죠”",
        body_or_summary=(
            "올 6월경 국내 해킹 피해 업체들이 경찰에 낸 접속 기록은 1.4TB에 달했다. "
            "병원과 학원 등 90여 곳에서 개인정보를 빼낸 일당은 지난달 이렇게 붙잡혔다. "
            "이 AI 분석 도구를 만든 건 서울경찰청 사이버프로파일링팀이다."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.donga.com/news/1908",
    )
    profiler_cand = normalizer.normalize(profiler_rec, now=now)
    assert profiler_cand.map_eligible is False
    profiler_sev, _, _ = evaluate_record_severity(
        profiler_cand.content_text,
        base_incident_type=profiler_cand.incident_type,
        source_id=profiler_cand.source_id,
        regions=profiler_cand.regions,
    )
    assert profiler_sev == SeverityLevel.INFO

    sent_gate_rec = SimpleNamespace(
        id=1909,
        source_id="kr-yonhap-society-rss",
        title="지자체 공간정보 혁신 워크숍 개최",
        body_or_summary=(
            "이번 워크숍에서는 드론 활용 지적측량 기법이 소개됐다. "
            "또한 올여름 호우 당시 대피가 어려운 주민을 지원한 사례를 공유했다."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/1909",
    )
    sent_gate_cand = normalizer.normalize(sent_gate_rec, now=now)
    assert sent_gate_cand.incident_type == "general_alert"
    assert sent_gate_cand.map_eligible is False


def test_p0_false_alarm_launcher_display_forfeiture_and_certification_calibration() -> None:
    """P0 regression tests: false-alarm text error, weather clearance, launcher display, civil forfeiture lawsuit, and unit certification."""
    now = utc_now()
    normalizer = RecordNormalizer()

    # 1. Ulleungdo disaster-text false alarm ('재난문자오류') -> INFO, map_eligible=False
    false_alarm_rec = SimpleNamespace(
        id=2072,
        source_id="kr-sbs-society-rss",
        title="이른 아침 경계경보에 놀란 울릉 주민…재난문자오류, 혼란 가중(종합)",
        body_or_summary="러시아 군용기의 울릉도 접근으로 24일 이른 아침 경계경보가 발령되면서 경북 울릉지역 주민들이 놀란 가슴을 쓸어내렸다.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://news.sbs.co.kr/news/2072",
    )
    fa_cand = normalizer.normalize(false_alarm_rec, now=now)
    assert fa_cand.map_eligible is False
    fa_sev, _, _ = evaluate_record_severity(fa_cand.content_text, base_incident_type=fa_cand.incident_type)
    assert fa_sev == SeverityLevel.INFO

    # 2. Weather advisory lifted ('풍랑주의보 해제') -> map_eligible=False, INFO
    lifted_rec = SimpleNamespace(
        id=1989,
        source_id="kr-yonhap-society-rss",
        title="울산 앞바다에 풍랑주의보 해제",
        body_or_summary="기상청은 울산 앞바다에 발효했던 풍랑주의보를 해제했다.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/1989",
    )
    lifted_cand = normalizer.normalize(lifted_rec, now=now)
    assert lifted_cand.map_eligible is False
    lifted_sev, _, _ = evaluate_record_severity(lifted_cand.content_text, base_incident_type=lifted_cand.incident_type)
    assert lifted_sev == SeverityLevel.INFO

    # 3. Missile launcher display ('미사일 발사대 과시') must not match '미사일 발사' CRITICAL or map as active launch
    launcher_rec = SimpleNamespace(
        id=1368,
        source_id="kr-channela-news-rss",
        title="이란, 지하터널 ‘미사일 발사대’ 과시 - 채널A",
        body_or_summary="이란, 지하터널 ‘미사일 발사대’ 과시 채널A",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.ichannela.com/news/1368",
    )
    launcher_cand = normalizer.normalize(launcher_rec, now=now)
    assert launcher_cand.map_eligible is False
    launcher_sev, _, _ = evaluate_record_severity(
        launcher_cand.content_text, base_incident_type=launcher_cand.incident_type
    )
    assert launcher_sev != SeverityLevel.CRITICAL

    # 4. Civil forfeiture lawsuit over past hacking funds ('몰수 소송') -> historical/legal follow-up (INFO)
    forfeit_rec = SimpleNamespace(
        id=2068,
        source_id="kr-yonhap-nk-rss",
        title="美법무부, 북한 바이낸스 해킹 자금 1조5천억원 몰수 소송",
        body_or_summary="미국 정부가 세계 최대 가상화폐 거래소인 바이낸스 해킹으로 북한이 탈취한 가상화폐를 몰수하기 위한 절차에 착수했다.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.yna.co.kr/view/2068",
    )
    forfeit_cand = normalizer.normalize(forfeit_rec, now=now)
    assert forfeit_cand.map_eligible is False
    forfeit_sev, _, _ = evaluate_record_severity(
        forfeit_cand.content_text, base_incident_type=forfeit_cand.incident_type
    )
    assert forfeit_sev == SeverityLevel.INFO

    # 5. US Army Patriot battery IBCS certification PR -> general_alert / INFO
    cert_rec = SimpleNamespace(
        id=802,
        source_id="us-indopacom-news-rss",
        title="Delta Battery makes Army history with first IBCS-Patriot enabled certification on peninsula",
        body_or_summary=(
            "CAMP HUMPHREYS, South Korea — Delta Battery, 6th Battalion, 52nd Air Defense Artillery Regiment, "
            "35th Air Defense Artillery Brigade, made military history in the Republic of Korea by successfully "
            "completing certification on the Integrated Air and Missile Defense Battle Command System (IBCS)."
        ),
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.pacom.mil/News/802",
    )
    cert_cand = normalizer.normalize(cert_rec, now=now)
    assert cert_cand.map_eligible is False
    cert_sev, _, _ = evaluate_record_severity(cert_cand.content_text, base_incident_type=cert_cand.incident_type)
    assert cert_sev == SeverityLevel.INFO

    # 6. News digest roundup -> INFO
    digest_sev, _, _ = evaluate_record_severity(
        "[연합뉴스 이 시각 헤드라인] - 10:30\n■ 러 군용기 동해 KADIZ 진입 후 이탈…울릉군에 한때 경계경보",
        base_incident_type="general_alert",
    )
    assert digest_sev == SeverityLevel.INFO


def test_p1_domestic_institution_gazetteer_overseas_hub_and_duplicate_consolidation(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """P1-1 regression tests: KEPCO/Samsung Securities HQ fallback regions, overseas hub accuracy, and duplicate merging."""
    from war_alarm.db.models import Source, SourceRecord
    from war_alarm.db.repositories import consolidate_duplicate_incidents, create_incident_with_link

    now = utc_now()
    normalizer = RecordNormalizer()

    # 1. KEPCO ('한전') without explicit city name resolves to '전남' (Naju HQ) over regulatory '개보위' ('서울')
    kepco_rec1 = SimpleNamespace(
        id=1276,
        source_id="kr-yonhap-society-rss",
        title="개보위, '152만명 개인정보 유출' 한전 조사 착수",
        body_or_summary="개인정보보호위원회가 한국전력 개인정보 유출 사고에 대한 조사에 착수했다.",
        published_at=now - timedelta(hours=2),
        observed_at=now - timedelta(hours=2),
        event_time=None,
        url="https://www.yna.co.kr/view/1276",
    )
    kepco_rec2 = SimpleNamespace(
        id=1743,
        source_id="kr-channela-news-rss",
        title="개보위, ‘150만명 정보 유출’ 한전 현장조사 착수 - 채널A",
        body_or_summary="개보위, ‘150만명 정보 유출’ 한전 현장조사 착수 채널A",
        published_at=now - timedelta(hours=1),
        observed_at=now - timedelta(hours=1),
        event_time=None,
        url="https://www.ichannela.com/news/1743",
    )
    kepco_cand1 = normalizer.normalize(kepco_rec1, now=now)
    kepco_cand2 = normalizer.normalize(kepco_rec2, now=now)
    assert kepco_cand1.incident_type == "cyber_attack"
    assert kepco_cand1.primary_region == "전남"
    assert kepco_cand1.map_eligible is True
    assert kepco_cand2.primary_region == "전남"
    assert kepco_cand2.map_eligible is True

    # 2. Samsung Securities ('삼성증권') without explicit city name resolves to '서울' and is map_eligible
    samsung_rec = SimpleNamespace(
        id=1388,
        source_id="kr-channela-news-rss",
        title="[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출 - 채널A",
        body_or_summary="[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출 채널A",
        published_at=now - timedelta(minutes=30),
        observed_at=now,
        event_time=None,
        url="https://www.ichannela.com/news/1388",
    )
    samsung_cand = normalizer.normalize(samsung_rec, now=now)
    assert samsung_cand.incident_type == "cyber_attack"
    assert samsung_cand.primary_region == "서울"
    assert samsung_cand.map_eligible is True

    # 3. Overseas region priority: Gulf of Finland -> 바르샤바 (not split between Moscow & Kyiv), EU Commission -> 브뤼셀 (not Frankfurt)
    gulf_rec_a = SimpleNamespace(
        id=823,
        source_id="intl-cnn-world-rss",
        title="Drone attack sets Russian cargo ship ablaze in Gulf of Finland",
        body_or_summary="Russia's Maritime Agency reported a drone attack on a cargo ship in the Gulf of Finland.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=None,
        url="https://www.cnn.com/world/823",
    )
    gulf_rec_b = SimpleNamespace(
        id=1627,
        source_id="intl-bbc-world-rss",
        title="Drone attack sets Russian cargo ship ablaze in Gulf of Finland",
        body_or_summary="Ukraine sources commented after a drone attack hit a Russian cargo ship in the Gulf of Finland.",
        published_at=now - timedelta(minutes=45),
        observed_at=now,
        event_time=None,
        url="https://www.bbc.com/news/1627",
    )
    gulf_cand_a = normalizer.normalize(gulf_rec_a, now=now)
    gulf_cand_b = normalizer.normalize(gulf_rec_b, now=now)
    assert gulf_cand_a.primary_region == "바르샤바"
    assert gulf_cand_b.primary_region == "바르샤바"

    eu_rec = SimpleNamespace(
        id=1521,
        source_id="intl-dw-world-rss",
        title="EU Commission confirms it was targeted in cyberattack using AI tools",
        body_or_summary="The European Commission confirmed a cyber intrusion targeting its cloud infrastructure.",
        published_at=now - timedelta(minutes=30),
        observed_at=now,
        event_time=None,
        url="https://www.dw.com/en/1521",
    )
    eu_cand = normalizer.normalize(eu_rec, now=now)
    assert eu_cand.primary_region == "브뤼셀"

    # 4. Duplicate consolidation merges fragmented KEPCO incidents across distinct sources and promotes to MULTI_SOURCE_CONFIRMED
    with sqlite_session_factory() as session:
        s1 = Source(
            id="kr-yonhap-society-rss",
            name="연합뉴스",
            url="https://www.yna.co.kr/rss/society.xml",
            source_type="rss",
            parser_type="rss_atom",
            poll_interval_seconds=60,
            is_enabled=True,
            is_official=False,
        )
        s2 = Source(
            id="kr-channela-news-rss",
            name="채널A",
            url="https://www.ichannela.com/rss",
            source_type="rss",
            parser_type="rss_atom",
            poll_interval_seconds=60,
            is_enabled=True,
            is_official=False,
        )
        session.add_all([s1, s2])
        session.flush()
        sr1 = SourceRecord(
            id=1276,
            source_id="kr-yonhap-society-rss",
            dedupe_key="d1",
            title=kepco_rec1.title,
            body_or_summary=kepco_rec1.body_or_summary,
            observed_at=now - timedelta(hours=2),
            normalized_payload=kepco_cand1.model_dump(mode="json"),
        )
        sr2 = SourceRecord(
            id=1743,
            source_id="kr-channela-news-rss",
            dedupe_key="d2",
            title=kepco_rec2.title,
            body_or_summary=kepco_rec2.body_or_summary,
            observed_at=now - timedelta(hours=1),
            normalized_payload=kepco_cand2.model_dump(mode="json"),
        )
        session.add_all([sr1, sr2])
        session.flush()
        inc1, _ = create_incident_with_link(
            session, candidate=kepco_cand1, source_record_id=sr1.id, link_reason="init1", now=now - timedelta(hours=2)
        )
        inc2, _ = create_incident_with_link(
            session, candidate=kepco_cand2, source_record_id=sr2.id, link_reason="init2", now=now - timedelta(hours=1)
        )
        session.commit()

        stats = consolidate_duplicate_incidents(session, window_hours=24)
        session.commit()
        assert stats["merged_incidents"] == 1
        assert stats["upgraded_multi_source"] == 1
        assert stats["remaining_incidents"] == 1
        merged_inc = session.get(Incident, inc1.id)
        assert merged_inc is not None
        assert merged_inc.verification_status == VerificationStatus.MULTI_SOURCE_CONFIRMED
        assert len(merged_inc.source_links) == 2





# ---------------------------------------------------------------------------
# T19 Step 3: abbreviated headlines (北/南, SRBM/SLBM/KN-n/화성-n, colloquial launch verbs) + two false positives
# ---------------------------------------------------------------------------


def _t19_normalize(title: str, body: str | None = None, *, rec_id: int = 19000) -> Any:
    now = utc_now()
    record = SimpleNamespace(
        id=rec_id,
        source_id="kr-yonhap-nk-rss",
        title=title,
        body_or_summary=body or title,
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        event_time=None,
        url=f"https://www.yna.co.kr/view/AKR20261124{rec_id}",
    )
    return RecordNormalizer().normalize(record, now=now)


def _t19_severity(cand: Any) -> SeverityLevel:
    sev, _, _ = evaluate_record_severity(cand.content_text, base_incident_type=cand.incident_type)
    return sev


@pytest.mark.parametrize(
    ("title", "min_severity"),
    [
        ("北, 동해로 SRBM 수발 쏴", SeverityLevel.HIGH),  # was general_alert/info and LLM priority 0
        ("北, 동해상으로 단거리탄도탄 발사", SeverityLevel.HIGH),  # was caution
        ("북 SLBM 발사", SeverityLevel.HIGH),  # was caution
        ("北, 화성-18형 동해상으로 발사", SeverityLevel.HIGH),
        ("북한 KN-23 쏴…합참 '포착'", SeverityLevel.HIGH),
        ("北 ICBM 동해로 발사", SeverityLevel.CRITICAL),
    ],
)
def test_t19_abbreviated_missile_headlines_are_not_missed_or_underrated(title: str, min_severity: SeverityLevel) -> None:
    from war_alarm.pipeline.classifier import classify_candidate_priority, should_classify_candidate

    cand = _t19_normalize(title)
    assert cand.incident_type == "missile"
    assert cand.report_kind == "event"
    order = [SeverityLevel.INFO, SeverityLevel.CAUTION, SeverityLevel.HIGH, SeverityLevel.CRITICAL]
    assert order.index(_t19_severity(cand)) >= order.index(min_severity)
    assert classify_candidate_priority(cand) == 1 and should_classify_candidate(cand)


def test_t19_abbreviated_north_korea_alone_no_longer_skips_the_llm() -> None:
    """北 is an ambiguous security cue now, so unclassified 北 headlines reach the LLM instead of priority 0."""
    from war_alarm.pipeline.classifier import classify_candidate_priority

    cand = _t19_normalize("北, 새해 맞아 평양서 열병식")
    assert cand.incident_type == "general_alert"
    assert classify_candidate_priority(cand) == 1


def test_t19_matching_copy_keeps_original_text_and_protects_compound_hanja() -> None:
    from war_alarm.pipeline.normalizer import normalize_for_matching

    assert normalize_for_matching("北, 南 연락사무소") == "북한, 남한 연락사무소"
    assert normalize_for_matching("北京 南京 越南 北海道") == "北京 南京 越南 北海道"
    cand = _t19_normalize("北, 동해로 SRBM 수발 쏴")
    assert "北" in cand.title  # the stored/displayed original is untouched


def test_t19_retrospective_trial_and_game_promo_false_positives_are_excluded() -> None:
    from war_alarm.pipeline.classifier import classify_candidate_priority

    trial = _t19_normalize(
        "2023년 북한 무인기 침범 … 책임자 1심 선고",
        "2023년 북한 무인기가 영공을 침범한 사건과 관련해 군 책임자에 대한 1심 선고가 내려졌다.",
        rec_id=19001,
    )
    assert trial.map_eligible is False
    assert trial.map_exclusion_reason == "historical_event"
    assert _t19_severity(trial) == SeverityLevel.INFO
    assert classify_candidate_priority(trial) == 0

    game = _t19_normalize(
        "신작 FPS '탄도미사일 발사' 이벤트",
        "신작 FPS 게임이 이용자 대상 탄도미사일 발사 이벤트를 진행한다. 업데이트 후 참여할 수 있다.",
        rec_id=19002,
    )
    assert game.map_eligible is False
    assert game.map_exclusion_reason == "non_security_lifestyle"
    assert _t19_severity(game) == SeverityLevel.INFO
    assert classify_candidate_priority(game) == 0


def test_t19_new_rules_do_not_overreach() -> None:
    # Capability claims and launcher reveals are not launches.
    claim = _t19_normalize("北, SRBM 개발 성공 주장…남한 위협 가능성", rec_id=19003)
    assert _t19_severity(claim) in (SeverityLevel.INFO, SeverityLevel.CAUTION)
    launcher = _t19_normalize("北, SRBM 발사대 공개", "북한이 신형 SRBM 발사대를 공개했다.", rec_id=19004)
    assert _t19_severity(launcher) in (SeverityLevel.INFO, SeverityLevel.CAUTION)
    # A drill is still a drill.
    drill = _t19_normalize("北, SLBM 모의 발사 훈련 실시", rec_id=19005)
    assert _t19_severity(drill) == SeverityLevel.CAUTION
    # A genuine game-company breach must not be swallowed by the game-promotion rule.
    breach = _t19_normalize(
        "게임사 이용자 개인정보 해킹 유출",
        "게임 이용자 계정 정보가 해킹으로 유출됐다. 업데이트 이벤트가 중단됐다.",
        rec_id=19006,
    )
    assert breach.map_exclusion_reason != "non_security_lifestyle"
    assert breach.incident_type == "cyber_attack"
    # Hwaseong city is not the missile family.
    city = _t19_normalize("경기 화성시 공장 화재", "경기 화성시 소재 공장에서 불이 났다.", rec_id=19007)
    assert city.incident_type != "missile"
