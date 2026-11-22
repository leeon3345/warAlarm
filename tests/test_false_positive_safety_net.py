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
