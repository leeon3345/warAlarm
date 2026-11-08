"""T13 보정 3: 해역/지자체 동음이의 매핑 회귀 테스트.

배경
----
`동해`(해역)의 canonical root는 `동해`이고 `동해시`(강원 지자체)의 canonical root는 `강원`이다
(`war_alarm.engine.rules.CANONICAL_ROOTS`). `IncidentLinker`의 G3 게이트는
`Mergeable(R1, R2) => Root(R1) == Root(R2)` 불변식을 강제하므로, 같은 해상 발사 사건을 다룬
두 기사가 각각 `동해` / `동해시`로 매핑되면 두 Incident는 영구히 분리되고 지도에도 마커가 둘
남는다. 이 테스트는 지역 매핑 단계에서 그 분기를 막는다 (병합 규칙은 추가하지 않는다).

재현 범위에 대한 주의
--------------------
서버 진단 1번(동해/동해시 Incident 조회)은 0행을 반환했고, 2026-11-08 기준 연합뉴스
북한·안보 피드의 실제 `동해` 기사 6건은 모두 '동해상' 표기를 써서 보정 전에도 `동해`로
매핑됐다. 따라서 아래 케이스는 서버에서 실제로 발생한 기사 제목이 아니라, 코드에서 분기가
가능함을 재현으로 확인한 표기 패턴이다.
"""

from __future__ import annotations

import pytest

from war_alarm.engine.rules import resolve_canonical_root
from war_alarm.pipeline.normalizer import RecordNormalizer


def _classify(text: str) -> tuple[str | None, list[str], str]:
    incident_type, _ = RecordNormalizer._classify_incident_and_keywords(text)
    primary, regions = RecordNormalizer._extract_regions(text, incident_type=incident_type)
    return primary, regions, incident_type


# ---------------------------------------------------------------------------
# 1. 해상 군사 사건에서 항·포구 별칭만 등장하면 해역이 1순위가 된다
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected_primary"),
    [
        # 항만 별칭만 등장: 낙하 지점은 지자체가 아니라 해역
        ("동해항 인근 해상에 미사일 낙하 추정", "동해"),
        ("동해 묵호 앞바다 미사일 탐지", "동해"),
        ("묵호항 북동쪽 공해상에 북한 탄도미사일 낙하", "동해"),
        # 해역 표기와 항만 표기가 함께 등장: 등장 순서와 무관하게 해역이 1순위
        ("합참 '北, 동해상 탄도미사일 발사'…동해항 조업 일시 중단", "동해"),
        ("동해항 조업 일시 중단…합참 '北, 동해상 탄도미사일 발사'", "동해"),
    ],
)
def test_maritime_projectile_event_prefers_sea_area_over_homonym_municipality(
    text: str, expected_primary: str
) -> None:
    primary, regions, incident_type = _classify(text)
    assert incident_type == "missile", f"사전 조건(사건 유형) 불일치: {incident_type}"
    assert primary == expected_primary
    assert resolve_canonical_root(primary) == "동해"
    assert regions[0] == expected_primary
    # 항만 언급 자체는 증거로 보존한다 (삭제하지 않는다)
    assert "동해시" in regions


def test_sea_area_priority_makes_two_phrasings_share_one_canonical_root() -> None:
    """서로 다른 출처가 각각 '동해상' / '동해항'으로 쓴 같은 사건이 한 root로 모인다."""
    primary_sea, _, _ = _classify("北, 동해상으로 탄도미사일 2발 발사")
    primary_port, _, _ = _classify("동해항 인근 해상에 북한 탄도미사일 낙하")

    assert resolve_canonical_root(primary_sea) == resolve_canonical_root(primary_port) == "동해"


# ---------------------------------------------------------------------------
# 2. 보정 대상이 아닌 경로는 그대로 유지된다
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected_primary"),
    [
        # 비군사 사건: 항만 별칭이어도 지자체가 유지된다
        ("동해시 묵호항에서 화재가 발생했다", "동해시"),
        ("묵호항 하역 작업 중 크레인 사고", "동해시"),
        # 행정구역을 직접 지칭한 별칭은 군사 기사에서도 재배치하지 않는다
        ("北 탄도미사일 발사, 동해시 어민 긴급 대피", "동해시"),
        ("강원 동해시청은 20일", "동해시"),
        # 철도·도로 복합어는 해역/지자체 어느 쪽으로도 매핑되지 않는다
        ("북한이 동해선 도로를 폭파했다", None),
    ],
)
def test_non_maritime_or_explicit_admin_mentions_keep_municipality(
    text: str, expected_primary: str | None
) -> None:
    primary, _, _ = _classify(text)
    assert primary == expected_primary


def test_sea_area_priority_does_not_apply_to_non_projectile_types() -> None:
    """military_exercise는 실제로 항만에서 열릴 수 있어 보정 대상에서 제외한다."""
    text = "한미 연합훈련, 동해항 일대에서 실시"
    primary, _, incident_type = _classify(text)
    assert incident_type == "military_exercise"
    assert primary == "동해시"


# ---------------------------------------------------------------------------
# 3. 해역 별칭 공백 보강: '동해 해상' / '동해에' 등이 더 이상 미탐지로 빠지지 않는다
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "북한, 동해 해상으로 순항미사일 발사",
        "北 미사일 동해 공해상 낙하",
        "북한이 동해에 미사일을 발사했다",
        "北, 동해 쪽으로 단거리 탄도미사일 발사",
        "北 탄도미사일, 동해 상공을 지나 낙하",
    ],
)
def test_open_sea_phrasings_resolve_to_sea_area(text: str) -> None:
    primary, regions, _ = _classify(text)
    assert primary == "동해", f"미탐지 또는 오매핑: primary={primary} regions={regions}"
    assert resolve_canonical_root(primary) == "동해"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("北, 서해 해상으로 해안포 사격", "서해"),
        ("남해 해상에서 선박 충돌", "남해"),
        # 지자체를 명시한 표기는 해역 별칭 보강에 영향받지 않는다
        ("경남 남해에서 열린 축제", "남해군"),
    ],
)
def test_sibling_sea_areas_follow_the_same_alias_rule(text: str, expected: str) -> None:
    primary, _, _ = _classify(text)
    assert primary == expected
