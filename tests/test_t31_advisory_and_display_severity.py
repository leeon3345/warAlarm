"""2026-12-11 demo review: rain advisory alone and capability-display reports must not become map alerts."""

from __future__ import annotations

import pytest

from war_alarm.domain.enums import SeverityLevel
from war_alarm.engine.rules import _evaluate_keyword_severity, evaluate_record_severity, is_capability_display_report


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("성남시 호우주의보 발효…시간당 30mm 비", SeverityLevel.LOW),
        ("경기 남부 호우 주의보, 내일 오전까지 비", SeverityLevel.LOW),
        ("서울 호우경보 발령", SeverityLevel.HIGH),
    ],
)
def test_rain_advisory_alone_is_low_but_warning_stays_high(text: str, expected: SeverityLevel) -> None:
    assert _evaluate_keyword_severity(text)[0] == expected


def test_rain_advisory_with_damage_cue_is_not_low() -> None:
    sev, _, _ = _evaluate_keyword_severity("성남 호우주의보 속 하천 산책로 침수, 주민 대피")
    assert sev not in (SeverityLevel.LOW, SeverityLevel.INFO)


@pytest.mark.parametrize(
    "text",
    [
        "중국 주하이 에어쇼서 군용 로봇견·무인기 대거 과시",
        "China shows off military robot dogs at Zhuhai Airshow",
        "서울 국제 방산 전시회 개막, 신형 장갑차 첫 공개",
    ],
)
def test_capability_display_without_event_is_low(text: str) -> None:
    assert is_capability_display_report(text)
    assert _evaluate_keyword_severity(text)[0] == SeverityLevel.LOW


@pytest.mark.parametrize("text", ["북한 열병식서 신형 ICBM 공개", "North Korea military parade shows new ICBM"])
def test_north_korean_display_stays_caution(text: str) -> None:
    assert is_capability_display_report(text)
    assert _evaluate_keyword_severity(text)[0] == SeverityLevel.CAUTION


@pytest.mark.parametrize(
    "text",
    [
        "북한, 열병식 이튿날 탄도미사일 발사했다",
        "에어쇼 연습 중 전투기 추락…조종사 사망",
    ],
)
def test_display_context_with_real_event_keeps_event_severity(text: str) -> None:
    assert not is_capability_display_report(text)
    assert _evaluate_keyword_severity(text)[0] not in (SeverityLevel.LOW, SeverityLevel.INFO)


def test_full_evaluator_applies_display_rule() -> None:
    sev, _, reason = evaluate_record_severity("중국 주하이 에어쇼서 군용 로봇견·무인기 대거 과시")
    assert sev in (SeverityLevel.LOW, SeverityLevel.INFO), reason
