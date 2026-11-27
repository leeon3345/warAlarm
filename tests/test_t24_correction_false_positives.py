"""T24: correction detection must not fire on non-alert texts or on misfire-PREVENTION follow-ups.

Real data behind it: incident #4216 (headline "선거법 공소시효 만료 D-7…", an election-law story from Yonhap) carried the badge
"경보 문자 정정 있음". The headline never was a correction. Two Ministry-of-Interior stories about training civil-defence staff
to PREVENT 재난문자 오발송 had been linked to it (shared region 경북) and one of them was read as a correction.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.db.base import Base
from war_alarm.db.models import Incident
from war_alarm.db.repositories import find_correction_target_incidents
from war_alarm.domain.corrections import CORRECTION_KIND_ALERT_MISFIRE
from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.pipeline.normalizer import classify_correction_kind, is_correction_report

from test_t19_correction_reports import _candidate  # noqa: E402  (tests dir is on sys.path)

T0 = datetime(2026, 11, 24, 8, 0, 0, tzinfo=timezone.utc)

# --- real #4216 material (titles and lead text as stored in source_records 293858, 293712, 294543) -------------------
ELECTION_TITLE = "선거법 공소시효 만료 D-7…경북 기초단체장 4명 송치·1명 수사(종합)"
ELECTION_LEAD = (
    "(안동=연합뉴스) 김선형 기자 = 6·3 지방선거 관련 일반 선거범죄 공소시효 만료를 일주일 앞두고 "
    "공직선거법 위반 혐의로 경북지역 현직 기초자..."
)
MOIS_TRAINING_TITLE_1 = "행안부, '경북도 재난문자 오발송'에 민방위 담당자 특별교육"
MOIS_TRAINING_LEAD_1 = (
    "▲ 24일 울릉군 지역에 실제 상황과 다른 재난문자가 오발송 됐다. 행정안전부는 민방위 경보 발령·전달 과정에서 "
    "발생할 수 있는 재난문자 오발송을 방지하기 위해 다음 달 2∼4일 전국 16개 시도 민방위 경보 담당자 170여 명을 "
    "대상으로 특별교육을 실"
)
MOIS_TRAINING_TITLE_2 = "“민방위 재난문자 오발송 막는다”전국 민방위 경보 담당자 교육·훈련 강화"
MOIS_TRAINING_LEAD_2 = (
    "- 다양한 민방공 상황을 가정한 재난문자 오발송 방지 특별 교육 실시 행정안전부 ( 장관 윤호중 ) 는 민방위 경보 발령 · "
    "전달 과정에서 발생할 수 있는 재난문자 오발송을 방지하기 위해"
)

# --- real corrections that must keep working (existing T19/T21 tests also cover them) --------------------------------
ULLEUNG_2692 = "북 항공기도 영공 침범도 '오류'…울릉 문자 혼선, 왜"
ULLEUNG_2805 = "잘못 보낸 '북한 항공기' 경보 문자…\"전쟁 났나\" 당황"
ULLEUNG_2072 = "이른 아침 경계경보에 놀란 울릉 주민…재난문자오류, 혼란 가중(종합)"


def test_election_story_is_not_a_correction() -> None:
    assert is_correction_report(ELECTION_TITLE, ELECTION_LEAD) is False
    assert classify_correction_kind(ELECTION_TITLE, ELECTION_LEAD) is None


@pytest.mark.parametrize(
    ("title", "lead"),
    [
        (MOIS_TRAINING_TITLE_1, MOIS_TRAINING_LEAD_1),
        (MOIS_TRAINING_TITLE_2, MOIS_TRAINING_LEAD_2),
    ],
)
def test_misfire_prevention_and_training_stories_are_not_corrections(title: str, lead: str) -> None:
    assert is_correction_report(title, lead) is False
    assert classify_correction_kind(title, lead) is None


@pytest.mark.parametrize(
    "title",
    [
        "선거 홍보 문자 오발송 사과…후보 측 '실수'",
        "광고 문자 오류로 발송…업체 정정",
        "후보 공약 문자 잘못 발송 논란, 선관위 조사",
        "카드 결제 문자 오발송 사과 은행 정정",
    ],
)
def test_non_alert_text_messages_are_not_alert_corrections(title: str) -> None:
    assert is_correction_report(title) is False
    assert classify_correction_kind(title) is None


def test_generic_text_message_sent_is_no_longer_an_alert_context() -> None:
    """The old context word `문자 발송` made any "정정 문자 발송" headline an alert correction."""
    assert is_correction_report("시청, 민원 안내 정정 문자 발송") is False
    # with a real alert word the same wording is still a correction
    assert is_correction_report("공습경보 사과…정정 문자 발송") is True


@pytest.mark.parametrize("title", [ULLEUNG_2692, ULLEUNG_2805, ULLEUNG_2072])
def test_real_ulleungdo_corrections_still_detected(title: str) -> None:
    assert is_correction_report(title) is True
    assert classify_correction_kind(title) == CORRECTION_KIND_ALERT_MISFIRE


def test_election_word_does_not_hide_a_real_alert_correction() -> None:
    """A strong alert word keeps the correction even when an election word shares the headline."""
    title = "선거 앞두고 울릉 경계경보 문자 오발송…주민 혼란"
    assert is_correction_report(title) is True


# ---------------------------------------------------------------------------
# Target matching: an alert-text correction may only refer to incidents that are about an alert
# ---------------------------------------------------------------------------
def _sqlite_session_factory() -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _event(session: Session, title: str, region: str, at: datetime) -> int:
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
        first_observed_at=at,
        last_observed_at=at,
        event_time=at,
    )
    session.add(inc)
    session.flush()
    return inc.id


def test_alert_text_correction_does_not_flag_unrelated_incidents_in_the_same_region() -> None:
    factory = _sqlite_session_factory()
    with factory() as session:
        alert_id = _event(session, "경북 울진 경계경보 발령…주민 대피 사이렌", "경북", T0 - timedelta(hours=2))
        accident_id = _event(session, "타이어 수리 작업하던 2명, 화물차·레커 사이에 끼여 사망", "경북", T0 - timedelta(hours=3))
        travel_id = _event(session, "[여행소식] 코레일관광네트웍스, 만휴정에서 합시다 트립", "경북", T0 - timedelta(hours=4))
        candidate = _candidate(
            1, "src_press", "잘못 보낸 '북한 항공기' 경보 문자…\"전쟁 났나\" 당황", region="경북", observed_at=T0, report_kind="correction"
        )
        targets = {inc.id for inc in find_correction_target_incidents(session, candidate=candidate)}
    assert alert_id in targets
    assert accident_id not in targets and travel_id not in targets
