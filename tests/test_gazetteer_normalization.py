"""Regression test suite for gazetteer normalization and theater geography (T13 / Stage A).

Covers:
1. Maritime theater vs Administrative entities (해역 vs 행정구역)
2. Homonyms, Ganghwa whitelist, and context boundaries (동음이의어·강화 화이트리스트·문맥 경계)
3. Out-of-body boilerplate contamination & over-deletion protection (본문 외 오염 제거 및 과도 삭제 방지)
4. City vs Military Facility separation (도시 행정구역 vs 군사시설 정식 명칭 분리)
5. Gazetteer metadata structure (type, precision: exact / representative / area) and unresolved fallback
6. Match evidence logging (원문 문자열, 위치, 적용 룰, canonical 이름)
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest

from war_alarm.domain.coordinates import (
    KOREA_THEATER_COORDINATES,
    KOREA_THEATER_GAZETTEER,
    GazetteerEntry,
    get_gazetteer_entry,
    resolve_coordinates,
)
from war_alarm.domain.keys import utc_now
from war_alarm.pipeline.normalizer import RecordNormalizer


REGRESSION_CASES = [
    # [해역 vs 행정구역]
    ("북한이 동해상으로 탄도미사일을 발사했다", "동해"),
    ("북, 동해로 단거리 미사일 2발 발사", "동해"),
    ("동해시 묵호항에서 화재가 발생했다", "동해시"),
    ("강원 동해시청은 20일", "동해시"),
    ("북한이 동해선 도로를 폭파했다", None),
    ("남해상에서 해군 훈련", "남해"),
    ("경남 남해군 주민들", "남해군"),
    ("서해 NLL 인근에서 포사격", "서해"),
    # [동음이의어 및 강화 화이트리스트 (A-4)]
    ("대북 억제력 강화 방안", None),
    ("경계태세를 강화했다", None),
    ("국방력 강화", None),
    ("대북 제재 강화", None),
    ("한미 협력 강화", None),
    ("감시 강화", None),
    ("인천 강화도 인근 해상", "강화도"),
    ("인천 강화군 교동도 해안 수색", "강화도"),
    ("북한이 화성-17형을 발사했다", None),
    ("경기 화성시에서", "화성시"),
    ("강원 고성군 통일전망대", "강원 고성"),
    ("경남 고성군", "경남 고성"),
    ("대청도 해병대", "대청도"),
    ("대청댐 수위", None),
    ("연평도 포격 14주기", "연평도"),
    # [도시 이름 vs 군사시설 분리 (A-5)]
    ("평택시 지역 축제", "평택"),
    ("캠프 험프리스 주한미군", "캠프 험프리스"),
    ("오산시청 민원실", "오산"),
    ("오산 공군기지 비행훈련", "오산 공군기지"),
    ("군산시청 브리핑", "군산"),
    ("군산 공군기지 연합훈련", "군산 공군기지"),
    ("동두천시 소요산 축제", "동두천"),
    ("캠프 케이시 순환배치", "캠프 케이시"),
    ("칠곡 왜관읍 주민 대피 훈련", "왜관"),
    ("캠프 캐롤 물자 수송", "캠프 캐롤"),
    # [바이라인(dateline) 제거 (A'-1)]
    ("(서울=연합뉴스) 윤보람 기자 = 북한은 7일 전 지역이 대체로 맑겠다고 기상청이 예보했다.", None),
    ("(서울=연합뉴스) 합참은 북한이 동해상으로 탄도미사일을 발사했다고 밝혔다", "동해"),
    ("(베이징=연합뉴스) 김현정 특파원 = 중국 공산당 권력 서열 5위인 차이치 상무위원이 면담했다.", None),
    ("SEOUL, Nov 7 (Reuters) - North Korea fired a ballistic missile into the East Sea", "동해"),
    # [영문 변형어 단어 경계 (A'-2)]
    ("Osan Air Base", "오산 공군기지"),
    ("Osan", "오산"),
    ("Mimosan festival", None),
    ("bipartisan agreement", None),
    # ["인천 강화" 오탐 방지 (A'-3)]
    ("인천 강화된 경계태세", "인천"),
    ("인천 강화 방침", "인천"),
]


@pytest.mark.parametrize("text,expected", REGRESSION_CASES)
def test_gazetteer_normalization_cases(text: str, expected: str | None) -> None:
    """Every regression case must match expected canonical name with exact equality (expected == actual)."""
    primary, _ = RecordNormalizer._extract_regions(text)
    assert primary == expected


CONTAMINATED_ARTICLES = [
    (
        "합참, 동해상 탄도미사일 포착",
        "합동참모본부는 오늘 아침 동해상으로 발사된 탄도미사일을 포착했다고 발표했다.\n\n[관련기사]\n- 제주 서귀포 강정마을 방문\n- 서울 용산 전쟁기념관",
        "동해",
        ["동해"],
    ),
    (
        "한미 군 당국, 대북 억제 연합 훈련 실시",
        "한미 군 당국은 공중 초계 비행 훈련을 마쳤다.\n\n[많이 본 뉴스]\n1. 부산 해운대 모래축제\n2. 인천 송도 컨벤시아 행사",
        None,
        [],
    ),
    (
        "北, 한미 훈련 비난 담화 발표",
        "북한 외무성은 국방력 강화를 지속하겠다고 위협했다.\n\n▶ 관련기사\n- 인천 강화군 교동도 안보관광 재개\n- 대전 국립현충원 참배",
        None,
        [],
    ),
]


@pytest.mark.parametrize("title,body,expected_primary,expected_regions", CONTAMINATED_ARTICLES)
def test_out_of_body_contamination_stripped(
    title: str,
    body: str,
    expected_primary: str | None,
    expected_regions: list[str],
) -> None:
    record = SimpleNamespace(
        id=999,
        source_id="kr-yonhap-nk-rss",
        title=title,
        body_or_summary=body,
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://example.com/test",
    )
    normalizer = RecordNormalizer()
    candidate = normalizer.normalize(record)
    assert candidate.primary_region == expected_primary
    assert candidate.regions == expected_regions


def test_boilerplate_regex_does_not_truncate_inline_or_sentence_start_mentions() -> None:
    """A-3: Inline mentions of '관련 기사' or line-initial '주요 뉴스로 다뤄진 ...' must NOT truncate body."""
    # Case 1: Inline mention of '관련 기사' followed by '동해상으로'
    body_inline = "합참 관계자는 관련 기사에 대해 언급하지 않았다. 북한은 동해상으로 단거리 탄도미사일을 발사했다."
    cleaned_inline = RecordNormalizer.strip_boilerplate_sections(body_inline)
    assert cleaned_inline == body_inline
    primary_1, regions_1 = RecordNormalizer._extract_regions(cleaned_inline)
    assert primary_1 == "동해"
    assert regions_1 == ["동해"]

    # Case 2: Mid-body line starting with '주요 뉴스로 다뤄진 ...' (not a bracketed/symbol header)
    body_midline = (
        "한미 당국은 연합방위태세를 점검했다.\n"
        "주요 뉴스로 다뤄진 이번 훈련은 동해상에서 사흘간 진행됐다."
    )
    cleaned_midline = RecordNormalizer.strip_boilerplate_sections(body_midline)
    assert cleaned_midline == body_midline
    primary_2, regions_2 = RecordNormalizer._extract_regions(cleaned_midline)
    assert primary_2 == "동해"
    assert regions_2 == ["동해"]


def test_boilerplate_removal_warns_when_exceeding_50_percent(caplog: pytest.LogCaptureFixture) -> None:
    """A-3: Emit a warning log if boilerplate removal deletes > 50% of the original body length."""
    short_main = "합참 발표."
    long_footer = "\n[관련기사]\n" + ("- 부산 해운대 행사 소식 안내 및 지역 축제 일정 요약\n" * 10)
    raw = short_main + long_footer

    with caplog.at_level(logging.WARNING, logger="war_alarm.pipeline.normalizer"):
        cleaned = RecordNormalizer.strip_boilerplate_sections(raw)

    assert cleaned == short_main
    assert any("Boilerplate stripping removed >50% of body text" in rec.message for rec in caplog.records)


def test_city_and_military_facility_separation() -> None:
    """A-5: Cities map to admin + representative city-hall coordinates; bases map to facility + exact coordinates."""
    city_facility_pairs = [
        ("평택", (36.9921, 127.1129), "캠프 험프리스", (36.9602, 127.0306)),
        ("오산", (37.1498, 127.0772), "오산 공군기지", (37.0906, 127.0304)),
        ("군산", (35.9677, 126.7366), "군산 공군기지", (35.9038, 126.6158)),
        ("동두천", (37.9035, 127.0605), "캠프 케이시", (37.9275, 127.0549)),
        ("왜관", (35.9953, 128.4017), "캠프 캐롤", (35.9906, 128.4192)),
    ]
    for city_name, city_coords, fac_name, fac_coords in city_facility_pairs:
        city_entry = get_gazetteer_entry(city_name)
        fac_entry = get_gazetteer_entry(fac_name)
        assert city_entry is not None, f"Missing city entry {city_name}"
        assert fac_entry is not None, f"Missing facility entry {fac_name}"

        assert city_entry.type == "admin"
        assert city_entry.precision == "representative"
        assert (city_entry.latitude, city_entry.longitude) == city_coords

        assert fac_entry.type == "facility"
        assert fac_entry.precision == "exact"
        assert (fac_entry.latitude, fac_entry.longitude) == fac_coords
        assert city_coords != fac_coords


def test_gazetteer_data_structure_types_and_precision() -> None:
    """A-6, B-1, B'-1, B'-2: Verify gazetteer items enforce exact (point facilities/islands), representative (admin/admin_north/sea_area/county approximations), and area (DMZ/MDL)."""
    assert len(KOREA_THEATER_GAZETTEER) >= 75

    valid_types = {"sea_area", "admin", "admin_north", "island", "facility", "military_site"}
    valid_precisions = {"exact", "representative", "area"}
    # '연포' has no Wikidata ko label; it is verified through its operator-approved English
    # label ('Yonpo Airfield', 0.105 km) and is therefore 'exact' again.
    exact_nk_facilities = {
        "순안",
        "동창리",
        "풍계리",
        "영변",
        "선덕",
        "연포",
        "무수단리",
    }

    for name, entry in KOREA_THEATER_GAZETTEER.items():
        assert entry.name == name
        assert entry.type in valid_types, f"{name} has invalid type: {entry.type}"
        assert entry.precision in valid_precisions, f"{name} has invalid precision: {entry.precision}"
        assert 33.0 <= entry.latitude <= 43.0, f"{name} latitude out of Peninsula bounds: {entry.latitude}"
        assert 124.0 <= entry.longitude <= 132.5, f"{name} longitude out of Peninsula bounds: {entry.longitude}"
        assert isinstance(entry.source, str) and len(entry.source) > 0
        assert isinstance(entry.needs_review, bool)

        # A-6, B'-1, B'-2, B''-4 rule verification:
        if name == "군사분계선":
            assert entry.precision == "area", "군사분계선 (DMZ/MDL) must have precision='area'"
            assert entry.needs_review is True
        elif entry.type in ("admin", "admin_north", "sea_area") or name == "서해5도":
            assert entry.precision == "representative", f"{name} ({entry.type}) must have precision='representative'"
        elif entry.type in ("facility", "island"):
            assert entry.precision == "exact", f"{name} ({entry.type}) must have precision='exact'"
        elif entry.type == "military_site":
            if name in exact_nk_facilities:
                assert entry.precision == "exact", f"{name} facility must have precision='exact'"
            else:
                assert entry.precision == "representative", f"{name} county/city/cape approximation must have precision='representative'"

        # B''-4: unverified entries can NEVER be exact, and exact entries MUST have needs_review=False
        if entry.source == "unverified":
            assert entry.needs_review is True, f"{name} with source='unverified' must have needs_review=True"
            assert entry.precision != "exact", f"{name} with source='unverified' cannot have precision='exact'"
        if entry.precision == "exact":
            assert entry.needs_review is False, f"{name} with precision='exact' must have needs_review=False"
            assert entry.source != "unverified", f"{name} with precision='exact' cannot have source='unverified'"

    # 동해·서해·남해 해역 좌표는 precision=representative 여야 함
    for sea in ("동해", "서해", "남해"):
        entry = get_gazetteer_entry(sea)
        assert entry is not None, f"Missing gazetteer entry for {sea}"
        assert entry.type == "sea_area"
        assert entry.precision == "representative"

    # 모든 시·군·도 행정구역은 precision=representative 여야 함
    for admin_loc in ("서울", "경기", "파주", "철원", "평택", "오산", "군산", "동두천", "왜관", "동해시", "남해군", "화성시", "강원 고성", "경남 고성"):
        entry = get_gazetteer_entry(admin_loc)
        assert entry is not None, f"Missing gazetteer entry for {admin_loc}"
        assert entry.type == "admin"
        assert entry.precision == "representative"

    # 군사시설 및 도서는 precision=exact 여야 함
    for exact_loc in ("백령도", "연평도", "강화도", "판문점", "캠프 험프리스", "오산 공군기지", "군산 공군기지", "캠프 케이시", "캠프 캐롤"):
        entry = get_gazetteer_entry(exact_loc)
        assert entry is not None, f"Missing gazetteer entry for {exact_loc}"
        assert entry.precision == "exact"


def test_b_double_prime_4_wikidata_sources_are_pass_verified_in_report() -> None:
    """B''-4: a verified (needs_review=False) coordinate must be backed by a PASS in the report file.

    The report is produced by `scripts/verify_gazetteer_wikidata.py`, which queries
    wbsearchentities / wbgetentities and compares the recorded coordinate with P625.
    """
    import json
    from pathlib import Path

    report_path = (
        Path(__file__).resolve().parent.parent / "scripts" / "output" / "gazetteer_wikidata_verification.json"
    )
    assert report_path.exists(), (
        f"missing Wikidata verification evidence: {report_path}. "
        "Run: .venv/bin/python scripts/verify_gazetteer_wikidata.py"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    verdicts = {row["name"]: row for row in report["results"]}

    for name, entry in KOREA_THEATER_GAZETTEER.items():
        if entry.needs_review:
            # Entries still under review may carry any provenance, verified or not.
            continue

        # 1. A trusted coordinate is never left with an 'unverified' provenance.
        assert entry.source != "unverified", f"{name}: needs_review=False but source='unverified'"

        # 2. If the provenance is a Wikidata Q-ID, it must have the documented shape ...
        if entry.source.startswith("wikidata/"):
            qid = entry.source.split("/", 1)[1]
            assert re.fullmatch(r"Q[1-9][0-9]*", qid), f"{name}: malformed Wikidata id {entry.source!r}"

            # ... and it must be recorded as PASS in the verification report.
            row = verdicts.get(name)
            assert row is not None, f"{name}: {entry.source} is not present in {report_path.name}"
            assert row["recorded_qid"] == qid, f"{name}: report checked {row['recorded_qid']}, gazetteer has {qid}"
            assert row["verdict"] == "PASS", f"{name} ({entry.source}): verdict={row['verdict']} — {row['reason']}"

    # Every row the report marks as not PASS must be reverted in the gazetteer.
    for row in report["results"]:
        if row["verdict"] == "PASS":
            continue
        entry = KOREA_THEATER_GAZETTEER[row["name"]]
        assert entry.needs_review is True, (
            f"{row['name']}: report verdict is {row['verdict']} ({row['reason']}) but needs_review=False"
        )
        assert entry.precision != "exact", (
            f"{row['name']}: report verdict is {row['verdict']} but precision is still 'exact'"
        )


def test_resolve_coordinates_unresolved_handling() -> None:
    """A-1: Default fallback_to_default=False returns None for unresolved regions."""
    assert resolve_coordinates(None) is None
    assert resolve_coordinates("") is None
    assert resolve_coordinates("미지정") is None
    assert resolve_coordinates("완전히알수없는지역XYZ") is None
    assert resolve_coordinates(None, text_hint="북, 핵전쟁 억제력 강화 담화") is None
    assert resolve_coordinates(None, text_hint="대청댐 수위 상승") is None

    # Explicit fallback_to_default=True still provides Seoul center jitter when requested
    coord_fallback = resolve_coordinates(None, fallback_to_default=True)
    assert coord_fallback is not None
    assert 37.0 <= coord_fallback[0] <= 38.0
    assert 126.5 <= coord_fallback[1] <= 127.5


def test_region_match_evidence_logging(caplog: pytest.LogCaptureFixture) -> None:
    """A-7: Every region match emits a log with (raw, span, rule, canonical)."""
    with caplog.at_level(logging.INFO, logger="war_alarm.pipeline.normalizer"):
        primary, regions = RecordNormalizer._extract_regions("합참, 북한이 동해상으로 미사일을 발사했다고 발표")

    assert primary == "동해"
    assert regions == ["동해"]
    match_logs = [r.message for r in caplog.records if "Region match:" in r.message]
    assert len(match_logs) == 1
    assert "raw='동해상'" in match_logs[0]
    assert "span=(8, 11)" in match_logs[0]
    assert "rule='hangul_longest_match:동해상'" in match_logs[0]
    assert "canonical='동해'" in match_logs[0]


@pytest.mark.parametrize(
    ("title", "body", "expected_primary", "expected_regions", "expected_dateline"),
    [
        (
            "[북한날씨] 전 지역 대체로 맑음",
            "(서울=연합뉴스) 윤보람 기자 = 북한은 7일 전 지역이 대체로 맑겠다고 기상청이 예보했다.",
            None,
            [],
            "서울",
        ),
        (
            "합참 발표",
            "(서울=연합뉴스) 합참은 북한이 동해상으로 탄도미사일을 발사했다고 밝혔다",
            "동해",
            ["동해"],
            "서울",
        ),
        (
            "북중 고위급 면담",
            "(베이징=연합뉴스) 김현정 특파원 = 중국 공산당 권력 서열 5위인 차이치 상무위원이 면담했다.",
            None,
            [],
            "베이징",
        ),
        (
            "DPRK Missile Launch",
            "SEOUL, Nov 7 (Reuters) - North Korea fired a ballistic missile into the East Sea",
            "동해",
            ["동해"],
            "SEOUL",
        ),
        (
            "Naval Exercise Malabar 2026",
            "YOKOSUKA, Japan — U.S. Naval forces have joined forces in Funakoshi.",
            None,
            [],
            "YOKOSUKA, Japan",
        ),
        (
            "Senior Staff Talks",
            "CAMP H.M. SMITH, Hawaii — Senior leaders participated in the 28th talks.",
            None,
            [],
            "CAMP H.M. SMITH, Hawaii",
        ),
        (
            "국방부 정례 브리핑",
            "[서울=뉴시스] 홍길동 기자 = 국방부는 오늘 정례 브리핑을 열었다.",
            None,
            [],
            "서울",
        ),
        (
            "외교부 발표",
            "(서울=뉴스1) 김철수 기자 = 외교부는 대북 제재 방침을 재확인했다.",
            None,
            [],
            "서울",
        ),
    ],
)
def test_dateline_stripped_and_saved_separately(
    title: str,
    body: str,
    expected_primary: str | None,
    expected_regions: list[str],
    expected_dateline: str,
) -> None:
    """A'-1: Dateline location is stripped before region extraction and saved to dateline_location."""
    record = SimpleNamespace(
        id=1001,
        source_id="kr-yonhap-nk-rss",
        title=title,
        body_or_summary=body,
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://example.com/dateline-test",
    )
    cand = RecordNormalizer().normalize(record)
    assert cand.primary_region == expected_primary
    assert cand.regions == expected_regions
    assert cand.dateline_location == expected_dateline


def test_incheon_ganghwa_false_positives_not_mapped_to_ganghwado() -> None:
    """A'-3: '인천 강화된 경계태세' and '인천 강화 방침' must never map to '강화도'."""
    for phrase in ("인천 강화된 경계태세", "인천 강화 방침"):
        primary, regions = RecordNormalizer._extract_regions(phrase)
        assert primary != "강화도"
        assert "강화도" not in regions
        assert primary == "인천"
        assert regions == ["인천"]


@pytest.mark.parametrize(
    ("body", "expected_primary", "expected_dateline", "expect_body_unchanged"),
    [
        ("(사진=연합뉴스) 북한이 동해상으로 탄도미사일을 발사했다", "동해", None, True),
        ("합참은 발표했다. (그래픽=국방부 제공) 북한은 동해상으로 미사일을 발사했다.", "동해", None, True),
        ("(평양 조선중앙통신=연합뉴스) 북한은 국방력 강화 담화를 발표했다.", None, "평양", False),
        ("(서울=연합뉴스) 서울 용산 대통령실은 긴급 안보회의를 열었다", "서울", "서울", False),
    ],
)
def test_dateline_false_positive_protection_and_body_retention(
    body: str,
    expected_primary: str | None,
    expected_dateline: str | None,
    expect_body_unchanged: bool,
) -> None:
    """A''-1: Non-location labels before '=', mid-body parens, wire-relayed datelines, and body '서울' retention."""
    cleaned, dateline = RecordNormalizer.strip_dateline(body)
    assert dateline == expected_dateline
    if expect_body_unchanged:
        assert cleaned == body

    record = SimpleNamespace(
        id=2001,
        source_id="kr-yonhap-nk-rss",
        title="안보 속보",
        body_or_summary=body,
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://example.com/a-double-prime",
    )
    cand = RecordNormalizer().normalize(record)
    assert cand.primary_region == expected_primary
    assert cand.dateline_location == expected_dateline


def test_english_dateline_first_line_only_preserves_mid_body_uppercase_lines() -> None:
    """A''-1: English dateline regex only matches on line 1; mid-body ALL-CAPS lines (Fox style) are untouched."""
    fox_style_body = (
        "ABU DHABI, United Arab Emirates — At the opening of the world's largest energy conference in Abu Dhabi, "
        "artificial intelligence took center stage alongside oil and gas.\n\n"
        "OIL SQUEEZE TIGHTENS AS IRAN-BACKED ATTACKS CRIPPLE HORMUZ ESCAPE ROUTES — Officials warned of disruptions.\n\n"
        "SIGN UP TO GET THE POLITICS NEWSLETTER — More details followed in the afternoon session."
    )
    cleaned, dateline = RecordNormalizer.strip_dateline(fox_style_body)
    assert dateline == "ABU DHABI, United Arab Emirates"
    # Only the 34-char prefix "ABU DHABI, United Arab Emirates — " on line 1 is removed
    assert len(fox_style_body) - len(cleaned) == len("ABU DHABI, United Arab Emirates — ")
    assert "OIL SQUEEZE TIGHTENS AS IRAN-BACKED ATTACKS CRIPPLE HORMUZ ESCAPE ROUTES —" in cleaned
    assert "SIGN UP TO GET THE POLITICS NEWSLETTER —" in cleaned


def test_public_domain_fulltext_fetcher_whitelist_caching_ratelimit_and_failopen(tmp_path) -> None:
    """A''-2: Verify source whitelist, gating, trafilatura(favor_precision=True), 7d cache, rate-limit, and fail-open."""
    import httpx
    from war_alarm.config import Settings
    from war_alarm.pipeline.fulltext import PublicDomainFullTextFetcher

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test.db",
        fulltext_fetch_enabled=True,
        fulltext_cache_dir=tmp_path / "fulltext_cache",
        fulltext_min_domain_interval_sec=2.5,
        fulltext_timeout_sec=5.0,
    )

    # 1. Default whitelist includes only the 3 public-domain US military feeds
    assert set(settings.fulltext_allowed_source_ids) == {
        "us-indopacom-news-rss",
        "us-dod-releases-rss",
        "us-dvids-news-rss",
    }
    for excluded in ("kr-yonhap-nk-rss", "intl-bbc-asia-rss", "us-stripes-pacific-rss", "intl-foxnews-world-rss"):
        assert excluded not in settings.fulltext_allowed_source_ids

    request_log: list[tuple[str, str]] = []
    slept_intervals: list[float] = []
    fake_clock = [100.0]

    def _clock() -> float:
        return fake_clock[0]

    def _sleep(sec: float) -> None:
        slept_intervals.append(sec)
        fake_clock[0] += sec

    sample_html = """
    <html>
      <head><title>Seventh Air Force Readiness Exercise</title></head>
      <body>
        <article>
          <h1>Seventh Air Force Readiness Exercise</h1>
          <p>U.S. Air Force fighter wings assigned to Osan Air Base conducted a peninsula-wide readiness exercise
          to strengthen combined deterrence posture in the Republic of Korea.</p>
          <p>Airmen practiced rapid aircraft generation and command-and-control procedures across multiple shifts.</p>
        </article>
      </body>
    </html>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        request_log.append((str(request.url), request.headers.get("User-Agent", "")))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        if request.url.path == "/private/secret":
            return httpx.Response(200, text=sample_html)
        if request.url.path == "/fail":
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, text=sample_html)

    mock_client = httpx.Client(transport=httpx.MockTransport(_handler))
    fetcher = PublicDomainFullTextFetcher(
        settings,
        http_client=mock_client,
        clock=_clock,
        sleeper=_sleep,
    )
    normalizer = RecordNormalizer(fulltext_fetcher=fetcher)

    # 2.Excluded source (kr-yonhap-nk-rss) must NEVER trigger full-text fetch
    rec_yonhap = SimpleNamespace(
        id=3001,
        source_id="kr-yonhap-nk-rss",
        title="북한 탄도미사일 발사 규탄",
        body_or_summary="(서울=연합뉴스) 합참은 미사일 발사를 규탄했다.",
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://www.yna.co.kr/view/AKR202611070001",
    )
    cand_yonhap = normalizer.normalize(rec_yonhap)
    assert cand_yonhap.primary_region is None
    assert len(request_log) == 0

    # 3. Allowed source (us-dvids-news-rss) + Korea relevant + CAUTION+ + unresolved region -> fetches & extracts '오산 공군기지'
    rec_dvids = SimpleNamespace(
        id=3002,
        source_id="us-dvids-news-rss",
        title="USFK announces ballistic missile defense readiness exercise",
        body_or_summary="Seventh Air Force units participated in a combined ballistic missile defense exercise.",
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://www.dvidshub.net/news/578999/readiness-exercise",
    )
    cand_dvids = normalizer.normalize(rec_dvids)
    assert cand_dvids.primary_region == "오산 공군기지"
    assert "오산 공군기지" in cand_dvids.regions
    # Verify honest User-Agent and rate-limiting sleep between robots.txt and article GET on same domain
    assert len(request_log) == 2
    assert request_log[0][1] == settings.fulltext_user_agent
    assert len(slept_intervals) == 1
    assert abs(slept_intervals[0] - 2.5) < 1e-6

    # 4. Second normalization of same URL hits SHA-256 7-day cache (zero new HTTP requests)
    cand_cached = normalizer.normalize(rec_dvids)
    assert cand_cached.primary_region == "오산 공군기지"
    assert len(request_log) == 2

    # 5. robots.txt Disallow path is respected
    assert fetcher.fetch_fulltext(
        source_id="us-dvids-news-rss",
        url="https://www.dvidshub.net/private/secret",
    ) is None

    # 6. Fail-open: when upstream returns HTTP 503, normalizer completes with summary without raising
    rec_fail = SimpleNamespace(
        id=3003,
        source_id="us-dvids-news-rss",
        title="USFK ballistic missile defense posture update",
        body_or_summary="Commanders reviewed ballistic missile defense posture on the peninsula.",
        published_at=None,
        observed_at=None,
        event_time=None,
        url="https://www.dvidshub.net/fail",
    )
    cand_fail = normalizer.normalize(rec_fail)
    assert cand_fail.title == "USFK ballistic missile defense posture update"
    assert cand_fail.primary_region is None


def test_b0_user_agent_default_and_optional_contact_setting() -> None:
    """B-0: Default User-Agent has no URL ('WarAlarm/0.1 (crisis-monitor)'), and WAR_ALARM_USER_AGENT_CONTACT is optional."""
    from war_alarm.config import Settings
    from war_alarm.pipeline.fulltext import PublicDomainFullTextFetcher

    s_default = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test.db",
    )
    assert s_default.fulltext_user_agent == "WarAlarm/0.1 (crisis-monitor)"
    assert s_default.user_agent_contact is None
    fetcher_default = PublicDomainFullTextFetcher(s_default)
    assert fetcher_default.user_agent == "WarAlarm/0.1 (crisis-monitor)"

    s_contact = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test.db",
        user_agent_contact="ops@example.org",
    )
    fetcher_contact = PublicDomainFullTextFetcher(s_contact)
    assert fetcher_contact.user_agent == "WarAlarm/0.1 (crisis-monitor; +ops@example.org)"


def test_b1_north_korea_gazetteer_and_sunan_specificity_over_pyongyang() -> None:
    """B-1: Verify North Korean military sites (~30) & provinces (11), and '평양 순안' resolving to '순안' over '평양'."""
    nk_provinces = [e for e in KOREA_THEATER_GAZETTEER.values() if e.type == "admin_north"]
    nk_sites = [e for e in KOREA_THEATER_GAZETTEER.values() if e.type == "military_site" and e.name != "군사분계선"]
    assert len(nk_provinces) == 11
    assert len(nk_sites) >= 30

    pyongyang_entry = get_gazetteer_entry("평양")
    sunan_entry = get_gazetteer_entry("순안")
    assert pyongyang_entry is not None and pyongyang_entry.precision == "representative"
    assert sunan_entry is not None and sunan_entry.precision == "exact"

    # When '평양 순안' or both '평양' and '순안' appear, specific '순안' wins as primary_region
    primary, regions = RecordNormalizer._extract_regions("북한, 평양 순안 일대에서 탄도미사일 발사")
    assert primary == "순안"
    assert resolve_coordinates("평양", text_hint="북한, 평양 순안 일대에서 탄도미사일 발사") == (
        sunan_entry.latitude,
        sunan_entry.longitude,
    )

    # Korean and English aliases for major NK military sites
    for alias, expected in [
        ("서해위성발사장", "동창리"),
        ("소해위성발사장", "동창리"),
        ("Sohae", "동창리"),
        ("Punggye-ri", "풍계리"),
        ("녕변 핵시설", "영변"),
        ("Yongbyon", "영변"),
        ("Sinpo", "신포"),
        ("갈마비행장", "원산"),
        ("호도반도", "원산"),
        ("Wonsan", "원산"),
        ("동해위성발사장", "무수단리"),
    ]:
        p, _ = RecordNormalizer._extract_regions(f"북한 {alias} 동향 포착")
        assert p == expected, f"Alias {alias!r} expected {expected!r}, got {p!r}"


@pytest.mark.parametrize(
    ("text", "expected_incident_type", "expected_map_eligible", "expected_primary_region", "expected_exclusion_reason"),
    [
        # 1. 북한 날씨 기사 (비안보 일반 기사 -> 평양이 추출되더라도 마킹 제외)
        ("[북한날씨] 평양 아침 최저 -2도…서해 등 해상경보", "general_alert", False, "평양", "non_security_type"),
        # 2. 외교/인사 동정 기사 (비안보 일반 기사 -> 마킹 제외)
        ("주북 브라질대사, 평양 부임", "general_alert", False, "평양", "non_security_type"),
        # 3. 북한 평양 순안 탄도미사일 발사 (미사일 + 구체 거점 '순안' -> 마킹 허용)
        ("북한, 평양 순안 일대에서 탄도미사일 발사", "missile", True, "순안", None),
        # 4. 한국 민간 우주발사체 누리호 (비안보 -> missile 아님, 마킹 제외)
        ("누리호 4차 발사 성공", "general_alert", False, None, "non_security_type"),
        # 5-a. 북한 정찰위성 발사 통보 (지명 없을 때 -> satellite_launch, location_unknown으로 마킹 제외 후 unlocated_events 분리)
        ("북한, 정찰위성 발사 통보", "satellite_launch", False, None, "location_unknown"),
        # 5-b. 북한 동창리 정찰위성 발사 통보 (지명 있을 때 -> satellite_launch, 마킹 허용)
        ("북한, 동창리에서 정찰위성 발사 통보", "satellite_launch", True, "동창리", None),
        # 6. 민간 아파트 화재 대피 (화재 문맥 -> evacuation 아님, 마킹 제외)
        ("아파트 화재로 주민 50명 대피", "general_alert", False, None, "non_security_type"),
        # 7. 민간 드론쇼 행사 (드론쇼 문맥 -> border_clash 아님, 마킹 제외)
        ("한강 드론쇼 개최", "general_alert", False, None, "non_security_type"),
        # 8. 북한 오물풍선 살포 (border_clash + 경기 -> 마킹 허용)
        ("북한, 오물풍선 또 살포…경기 북부 낙하", "border_clash", True, "경기", None),
        # 9. 서해 NLL 인근 GPS 교란 (border_clash + 서해 -> 마킹 허용)
        ("서해 NLL 인근 GPS 교란 신호 탐지", "border_clash", True, "서해", None),
        # 10. 북한군 MDL 침범 경고사격 (border_clash + 군사분계선 -> 마킹 허용)
        ("북한군 10여명 MDL 침범…경고사격", "border_clash", True, "군사분계선", None),
        # 11. 한미 연합훈련 동해상 실시 (military_exercise + 동해 -> 마킹 허용)
        ("한미 연합훈련 동해상 실시", "military_exercise", True, "동해", None),
        # 12. 남북 장성급 군사회담 판문점 개최 (military_talks -> 마킹 제외, 목록만)
        ("남북 장성급 군사회담 판문점서 개최", "military_talks", False, "판문점", "non_security_type"),
        # 13. 후쿠시마 원전 오염수 방류 (민간 원전 문맥 -> nuclear_cbrn 아님, 마킹 제외)
        ("Fukushima nuclear plant water release", "general_alert", False, None, "non_security_type"),
    ],
)
def test_b4_incident_type_and_map_eligibility_gate_matrix(
    text: str,
    expected_incident_type: str,
    expected_map_eligible: bool,
    expected_primary_region: str | None,
    expected_exclusion_reason: str | None,
) -> None:
    """B-2, B-3, B-4: Verify refined incident_type taxonomy, exclusion blacklists, and map_eligible gate."""
    now = utc_now()
    record = SimpleNamespace(
        id=4001,
        source_id="kr-yonhap-nk-rss",
        title=text,
        body_or_summary=None,
        published_at=now,
        observed_at=now,
        event_time=now,
        url="https://example.com/b4-matrix",
    )
    cand = RecordNormalizer().normalize(record)
    assert cand.incident_type == expected_incident_type
    assert cand.map_eligible is expected_map_eligible
    assert cand.primary_region == expected_primary_region
    assert cand.map_exclusion_reason == expected_exclusion_reason


@pytest.mark.parametrize(
    ("title", "expected_incident_type", "expected_map_eligible"),
    [
        # B'-4: 단독 "도발" 은 border_clash 에서 제외
        ("北김여정, 바이낸스 사태에 美 정치적 도발", "general_alert", False),
        ("美전문가 北도발 공동대응 제약", "general_alert", False),
        # 구체적 접경 도발 행위 키워드("MDL 침범", "경고사격")가 있을 때만 border_clash
        ("북한군 MDL 침범…경고사격", "border_clash", True),
    ],
)
def test_b_prime_4_provocation_keyword_narrowing(
    title: str,
    expected_incident_type: str,
    expected_map_eligible: bool,
) -> None:
    """B'-4: Standalone '도발' must not trigger border_clash; concrete border act keywords are required."""
    now = utc_now()
    rec = SimpleNamespace(
        id=5001,
        source_id="kr-yonhap-nk-rss",
        title=title,
        body_or_summary=None,
        published_at=now,
        observed_at=now,
        event_time=now,
        url="https://example.com/b-prime-4",
    )
    cand = RecordNormalizer().normalize(rec)
    assert cand.incident_type == expected_incident_type
    assert cand.map_eligible is expected_map_eligible


@pytest.mark.parametrize(
    ("title", "body", "expected_report_kind", "expected_map_eligible", "expected_exclusion_reason"),
    [
        (
            "中, 北미사일시험에 韓美훈련 거론",
            "(베이징=연합뉴스) 중국 외교부는 북한의 탄도미사일 시험발사에 대해 한미 연합훈련을 거론했다.",
            "reaction",
            False,
            "non_event_report",
        ),
        (
            "합참 北발사체 모두 공지하진 않아",
            "(서울=연합뉴스) 합동참모본부는 북한의 방사포 등 발사체를 모두 언론에 공지하진 않는다고 설명했다.",
            "analysis",
            False,
            "non_event_report",
        ),
        (
            "北, 미일 연합군사훈련 비난",
            "(평양 조선중앙통신=연합뉴스) 북한은 미일 연합군사훈련을 강하게 비난했다.",
            "reaction",
            False,
            "non_event_report",
        ),
        (
            "軍 北, 동해상으로 미상발사체 발사",
            "(서울=연합뉴스) 군 당국은 북한이 동해상으로 미상 발사체를 발사했다고 밝혔다.",
            "event",
            True,
            None,
        ),
    ],
)
def test_b_prime_5_report_kind_classification_and_map_gate(
    title: str,
    body: str,
    expected_report_kind: str,
    expected_map_eligible: bool,
    expected_exclusion_reason: str | None,
) -> None:
    """B'-5: Separate 'event' occurrence reports from 'reaction' and 'analysis' reports; only 'event' is map_eligible."""
    now = utc_now()
    rec = SimpleNamespace(
        id=5002,
        source_id="kr-yonhap-nk-rss",
        title=title,
        body_or_summary=body,
        published_at=now,
        observed_at=now,
        event_time=now,
        url="https://example.com/b-prime-5",
    )
    cand = RecordNormalizer().normalize(rec)
    assert cand.report_kind == expected_report_kind
    assert cand.map_eligible is expected_map_eligible
    assert cand.map_exclusion_reason == expected_exclusion_reason


def _yonhap_83_fixture_records() -> dict[int, SimpleNamespace]:
    """Parse tests/fixtures/yonhap_northkorea_83.xml into source-record-like namespaces keyed by 1-based item index.

    The fixture is the same input the reproducible measurement script
    (scripts/verify_b_prime_stage.py) consumes, so regression expectations stated in
    terms of #NN item numbers match the measured pipeline behaviour exactly.
    """
    from email.utils import parsedate_to_datetime
    from pathlib import Path
    import xml.etree.ElementTree as ET

    fixture_path = Path(__file__).resolve().parent / "fixtures" / "yonhap_northkorea_83.xml"
    root = ET.fromstring(fixture_path.read_text(encoding="utf-8"))
    records: dict[int, SimpleNamespace] = {}
    for idx, item in enumerate(root.findall(".//item"), start=1):
        pub_dt = parsedate_to_datetime((item.findtext("pubDate") or "").strip()).astimezone(timezone.utc)
        records[idx] = SimpleNamespace(
            id=idx,
            source_id="kr-yonhap-nk-rss",
            title=(item.findtext("title") or "").strip(),
            body_or_summary=(item.findtext("description") or "").strip(),
            published_at=pub_dt,
            observed_at=pub_dt,
            event_time=pub_dt,
            url=(item.findtext("link") or "").strip(),
        )
    return records


def test_b_prime_3_and_6_event_clustering_and_unlocated_events() -> None:
    """B'-3 & B'-6: Verify digest exclusion, follow-up clustering within the anchor window, and region propagation."""
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 1, 21, 10, tzinfo=timezone.utc)

    # 1. Digest headline roundup article (#38) -> is_digest=True, map_exclusion_reason='digest_article'
    digest_rec = SimpleNamespace(
        id=38,
        source_id="kr-yonhap-nk-rss",
        title="[연합뉴스 이 시각 헤드라인] - 10:30",
        body_or_summary="■ 北, 황해북도 일대서 동해상으로 단거리 탄도미사일 수발 발사...",
        published_at=t0,
        observed_at=t0,
        event_time=t0,
        url="https://example.com/38",
    )
    digest_cand = normalizer.normalize(digest_rec)
    assert digest_cand.is_digest is True
    assert digest_cand.map_eligible is False
    assert digest_cand.map_exclusion_reason == "digest_article"

    # 2. The 3 Nov 6 anti-aircraft & cruise missile articles (#27 no region, #24 & #23 have '동해') -> 1 located cluster ('동해')
    cruise_items = [
        (27, 0, "北 신형 반항공미사일·장거리전략순항미사일 시험발사", "북한이 신형 반항공미사일과 장거리전략순항미사일을 시험발사했다."),
        (24, 25, "北 신형 반항공미사일·장거리전략순항미사일 시험발사(종합)", "북한이 동해상에서 신형 반항공미사일과 장거리전략순항미사일을 시험발사했다."),
        (23, 120, "北, 신형 반항공미사일·장거리전략순항미사일 시험발사(종합2보)", "북한이 동해상에서 신형 반항공미사일과 장거리전략순항미사일을 시험발사했다."),
    ]

    members = [candidate_to_cluster_member(digest_cand)]
    for item_id, offset_min, title, body in cruise_items:
        ts = t0 + timedelta(minutes=offset_min)
        rec = SimpleNamespace(
            id=item_id,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary=body,
            published_at=ts,
            observed_at=ts,
            event_time=ts,
            url=f"https://example.com/{item_id}",
        )
        cand = normalizer.normalize(rec)
        members.append(candidate_to_cluster_member(cand))

    clusterer = EventClusterer()
    clusters = clusterer.cluster_members(members)
    located = [c for c in clusters if c.map_eligible]

    # Exactly 1 located cluster (3 articles, region propagated to '동해', representative is (종합2보))
    assert len(located) == 1
    assert located[0].region == "동해"
    assert located[0].article_count == 3
    assert located[0].source_count == 1
    assert "종합2보" in located[0].representative_title
    # The digest article never forms or joins a map cluster.
    assert all(not m.is_digest for c in clusters for m in c.members)


def test_b_double_prime_2_cluster_munition_articles_are_two_distinct_events() -> None:
    """B''-2: the 6 cluster-munition articles are TWO different events, so they must never merge across groups.

    Measured ground truth on tests/fixtures/yonhap_northkorea_83.xml:
      - 11/1 tactical BALLISTIC missile cluster-warhead test ("13ha"): #79, #77, #73, #66
      - 11/3 CRUISE missile cluster-warhead / vertical-strike test ("5~6ha"): #58, #53
    The earlier B'-3 expectation of "6 articles -> 1 merged cluster" was wrong: merging the two
    groups would erase the second event's marker and alert.

    Accepted (documented, not changed in B''): the 11/1 follow-ups #73 (+14.0h) and #66 (+29.6h)
    fall outside the fixed 12h anchor window and therefore form their own clusters.
    """
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    records = _yonhap_83_fixture_records()
    ballistic_group = {79, 77, 73, 66}
    cruise_group = {58, 53}

    normalizer = RecordNormalizer()
    members = []
    for item_id in sorted(ballistic_group | cruise_group):
        rec = records[item_id]
        cand = normalizer.normalize(rec, now=rec.published_at)
        members.append(candidate_to_cluster_member(cand))

    clusterer = EventClusterer()
    clusters = clusterer.cluster_members(members)
    cluster_id_sets = [frozenset(m.item_id for m in c.members) for c in clusters]

    # 1. No cluster may ever mix the two events.
    for ids in cluster_id_sets:
        assert not (ids & ballistic_group and ids & cruise_group), (
            f"cross-event merge between 11/1 ballistic and 11/3 cruise cluster-munition tests: {sorted(ids)}"
        )

    # 2. #79 + #77 (1보 + 종합, +2.35h, same source) merge into one cluster.
    assert frozenset({79, 77}) in cluster_id_sets, cluster_id_sets

    # 3. #58 + #53 (1보 + 종합, +4.70h, same source) merge into one cluster.
    assert frozenset({58, 53}) in cluster_id_sets, cluster_id_sets

    # 4. Documented current behaviour: the out-of-anchor follow-ups stay separate.
    assert frozenset({73}) in cluster_id_sets, cluster_id_sets
    assert frozenset({66}) in cluster_id_sets, cluster_id_sets
    assert len(clusters) == 4

    # 5. All six are location-unknown events (no region in title or lead).
    assert all(c.map_exclusion_reason == "location_unknown" for c in clusters)
    assert all(c.region is None for c in clusters)


# ===========================================================================
# 10. B''-1 & B''-3 Regression Tests (Clustering Precision & Report Kind)
# ===========================================================================
def test_b_double_prime_1_normalize_title_standalone_ru_and_acronyms() -> None:
    """B''-1: normalize_title_for_clustering must preserve '러시아'/'테러' and keep English acronyms whole."""
    from war_alarm.pipeline.clustering import (
        extract_event_title_bigrams,
        normalize_title_for_clustering,
    )

    # 1. '러시아 테러 경고' must NOT become '러시아시아 테러시아 경고'
    norm_terror = normalize_title_for_clustering("러시아 테러 경고")
    assert norm_terror == "러시아 테러 경고"
    assert "러시아시아" not in norm_terror
    assert "테러시아" not in norm_terror

    # 2. Standalone '러' in '北·러 군사협력' expands to '러시아'
    norm_nk_ru = normalize_title_for_clustering("北·러 군사협력")
    assert "북한" in norm_nk_ru
    assert "러시아" in norm_nk_ru
    assert "러시아시아" not in norm_nk_ru

    # 3. English acronyms ICBM / SRBM are preserved as whole tokens (no shared 'bm' bigram) and '미국' is removed as stopword
    bg_icbm = extract_event_title_bigrams("北, 美본토 겨냥 ICBM 발사(종합)")
    bg_srbm = extract_event_title_bigrams("北, 美·韓 연합훈련 앞두고 SRBM 발사")
    assert "icbm" in bg_icbm
    assert "srbm" in bg_srbm
    assert "bm" not in bg_icbm
    assert "bm" not in bg_srbm
    assert "미국" not in bg_icbm
    assert "미국" not in bg_srbm
    assert bg_icbm.isdisjoint(bg_srbm)


def test_b_double_prime_1_icbm_vs_srbm_within_48h_separated() -> None:
    """B''-1 regression #1: '北, 美본토 겨냥 ICBM 발사(종합)' vs '北, 美·韓 연합훈련 앞두고 SRBM 발사' -> 분리."""
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc)

    rec1 = SimpleNamespace(
        id=1,
        source_id="kr-yonhap-nk-rss",
        title="北, 美본토 겨냥 ICBM 발사(종합)",
        body_or_summary="북한이 대륙간탄도미사일(ICBM)을 발사했다.",
        published_at=t0,
        observed_at=t0,
        event_time=t0,
        url="https://example.com/1",
    )
    rec2 = SimpleNamespace(
        id=2,
        source_id="kr-yonhap-nk-rss",
        title="北, 美·韓 연합훈련 앞두고 SRBM 발사",
        body_or_summary="북한이 단거리탄도미사일(SRBM)을 발사했다.",
        published_at=t0 + timedelta(hours=3),
        observed_at=t0 + timedelta(hours=3),
        event_time=t0 + timedelta(hours=3),
        url="https://example.com/2",
    )

    m1 = candidate_to_cluster_member(normalizer.normalize(rec1))
    m2 = candidate_to_cluster_member(normalizer.normalize(rec2))
    clusters = EventClusterer().cluster_members([m1, m2])
    assert len(clusters) == 2


def test_b_double_prime_1_east_sea_ballistic_vs_west_sea_cruise_same_day_separated() -> None:
    """B''-1 regression #2: '동해 탄도미사일' vs '서해 순항미사일' 같은 날 -> 분리 (weapon + region conflict)."""
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 5, 2, 0, tzinfo=timezone.utc)

    rec_east = SimpleNamespace(
        id=10,
        source_id="kr-yonhap-nk-rss",
        title="북한, 동해상으로 탄도미사일 발사",
        body_or_summary="북한이 오늘 오전 동해상으로 탄도미사일을 발사했다.",
        published_at=t0,
        observed_at=t0,
        event_time=t0,
        url="https://example.com/10",
    )
    rec_west = SimpleNamespace(
        id=11,
        source_id="kr-yonhap-nk-rss",
        title="북한, 서해상으로 순항미사일 발사",
        body_or_summary="북한이 오늘 오후 서해상으로 순항미사일을 발사했다.",
        published_at=t0 + timedelta(hours=2),
        observed_at=t0 + timedelta(hours=2),
        event_time=t0 + timedelta(hours=2),
        url="https://example.com/11",
    )

    m_east = candidate_to_cluster_member(normalizer.normalize(rec_east))
    m_west = candidate_to_cluster_member(normalizer.normalize(rec_west))
    clusters = EventClusterer().cluster_members([m_east, m_west])
    assert len(clusters) == 2
    assert {c.region for c in clusters} == {"동해", "서해"}


def test_b_double_prime_1_same_source_followup_series_merged() -> None:
    """B''-1 regression #3: 같은 언론사 '(속보)' -> '(종합)' -> '(종합2보)' -> 병합."""
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)

    items = [
        (1, 0, "(속보) 합참, 北 동해상으로 탄도미사일 발사"),
        (2, 35, "합참, 北 동해상으로 탄도미사일 발사(종합)"),
        (3, 120, "합참, 北 동해상으로 탄도미사일 발사(종합2보)"),
    ]
    members = []
    for item_id, offset_min, title in items:
        ts = t0 + timedelta(minutes=offset_min)
        rec = SimpleNamespace(
            id=item_id,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary="합동참모본부는 북한이 동해상으로 탄도미사일을 발사했다고 밝혔다.",
            published_at=ts,
            observed_at=ts,
            event_time=ts,
            url=f"https://example.com/{item_id}",
        )
        members.append(candidate_to_cluster_member(normalizer.normalize(rec)))

    clusters = EventClusterer().cluster_members(members)
    assert len(clusters) == 1
    assert clusters[0].article_count == 3
    assert "종합2보" in clusters[0].representative_title


def test_b_double_prime_1_fixed_12h_anchor_window_no_chain_expansion() -> None:
    """B''-1 regression #5: 같은 사건 기사라도 12시간 고정 앵커 밖이면 분리 (중간 기사로 앵커가 연장되지 않음)."""
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)

    # Article 1 at t=0h (anchor), Article 2 at t=+8h (within 12h), Article 3 at t=+14h (6h after Art 2, but 14h after anchor t0!)
    items = [
        (1, 0, "북한 동해상으로 단거리 탄도미사일 2발 발사"),
        (2, 8, "북한 동해상으로 단거리 탄도미사일 2발 발사(종합)"),
        (3, 14, "북한 동해상으로 단거리 탄도미사일 2발 발사(종합2보)"),
    ]
    members = []
    for item_id, offset_hours, title in items:
        ts = t0 + timedelta(hours=offset_hours)
        rec = SimpleNamespace(
            id=item_id,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary="북한이 동해상으로 단거리 탄도미사일 2발을 발사했다.",
            published_at=ts,
            observed_at=ts,
            event_time=ts,
            url=f"https://example.com/{item_id}",
        )
        members.append(candidate_to_cluster_member(normalizer.normalize(rec)))

    clusters = EventClusterer().cluster_members(members)
    assert len(clusters) == 2
    counts = sorted(c.article_count for c in clusters)
    assert counts == [1, 2]


def test_b_double_prime_1_order_independence() -> None:
    """B''-1 regression #7: 동일한 기사 집합을 입력 순서를 바꿔 클러스터링해도 결과 동일."""
    import random
    from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member

    normalizer = RecordNormalizer()
    t0 = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)

    raw_articles = [
        (1, 0, "北 신형 반항공미사일·장거리전략순항미사일 시험발사", "북한이 시험발사했다."),
        (2, 25, "北 신형 반항공미사일·장거리전략순항미사일 시험발사(종합)", "북한이 동해상에서 시험발사했다."),
        (3, 120, "北, 신형 반항공미사일·장거리전략순항미사일 시험발사(종합2보)", "북한이 동해상에서 시험발사했다."),
        (4, 30, "북한, 서해상으로 단거리 탄도미사일 발사", "북한이 서해상으로 단거리 탄도미사일을 발사했다."),
        (5, 65, "북한, 서해상으로 단거리 탄도미사일 발사(종합)", "북한이 서해상으로 단거리 탄도미사일을 발사했다."),
        (6, 90, "北, 美본토 겨냥 ICBM 발사(종합)", "북한이 ICBM을 발사했다."),
    ]
    base_members = []
    for item_id, offset_min, title, body in raw_articles:
        ts = t0 + timedelta(minutes=offset_min)
        rec = SimpleNamespace(
            id=item_id,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary=body,
            published_at=ts,
            observed_at=ts,
            event_time=ts,
            url=f"https://example.com/{item_id}",
        )
        base_members.append(candidate_to_cluster_member(normalizer.normalize(rec)))

    clusterer = EventClusterer()
    baseline = [
        (c.cluster_id, c.region, c.article_count, tuple(m.item_id for m in c.members))
        for c in clusterer.cluster_members(base_members)
    ]

    rng = random.Random(42)
    for _ in range(10):
        shuffled = list(base_members)
        rng.shuffle(shuffled)
        perm_result = [
            (c.cluster_id, c.region, c.article_count, tuple(m.item_id for m in c.members))
            for c in clusterer.cluster_members(shuffled)
        ]
        assert perm_result == baseline


@pytest.mark.parametrize(
    ("title", "expected_kind"),
    [
        # B''-3 mandatory cases:
        ('北, 동해상으로 탄도미사일 발사…정부 "강력 규탄"', "event"),
        ('北, 동창리서 위성 발사…美 "안보리 결의 위반" 비난', "event"),
        ('北 탄도미사일 발사에 日 "강력 항의"', "reaction"),
        ("中, 北미사일시험에 韓美훈련 거론", "reaction"),
        ("北, 미일 연합군사훈련 비난", "reaction"),
        ("합참 北발사체 모두 공지하진 않아", "analysis"),
    ],
)
def test_b_double_prime_3_classify_report_kind_main_clause_occurrence(
    title: str,
    expected_kind: str,
) -> None:
    """B''-3: Event occurrence + trailing reaction clause must classify as 'event', while pure reaction/analysis stay separated."""
    from war_alarm.pipeline.normalizer import classify_report_kind

    assert classify_report_kind(title) == expected_kind







# ===========================================================================
# 12. B'''-1: operator-approved English labels for Q-IDs without a ko label
# ===========================================================================
def _load_wikidata_verify_module():
    """Import scripts/verify_gazetteer_wikidata.py as a module (it is not an installed package)."""
    import importlib.util
    from pathlib import Path
    import sys

    name = "verify_gazetteer_wikidata"
    if name in sys.modules:
        return sys.modules[name]
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "verify_gazetteer_wikidata.py"
    assert script_path.exists(), f"missing verification script: {script_path}"
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before exec so the script's own @dataclass can resolve its __module__.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_b_triple_prime_1_approved_en_labels_roster_is_exactly_two_entries() -> None:
    """B'''-1: only '연포' and '온천' may be verified through an approved English label.

    `approved_en_labels` is an operator approval recorded in the source tree, not something the
    verification script may infer. Adding a third entry REQUIRES explicit operator approval
    (see the GazetteerEntry docstring) - this test is the gate that forces that conversation.
    """
    approved = {
        name: entry.approved_en_labels
        for name, entry in KOREA_THEATER_GAZETTEER.items()
        if entry.approved_en_labels
    }
    assert approved == {
        "연포": ("Yonpo Airfield",),
        "온천": ("Onchon Air Base",),
    }, f"approved_en_labels roster changed without approval: {approved}"

    # Both are backed by a Wikidata Q-ID and are trusted coordinates.
    for name, qid in (("연포", "wikidata/Q17055735"), ("온천", "wikidata/Q7092029")):
        entry = KOREA_THEATER_GAZETTEER[name]
        assert entry.source == qid
        assert entry.needs_review is False
    # The approved precisions decided in B''-4 / B'''-1.
    assert KOREA_THEATER_GAZETTEER["연포"].precision == "exact"
    assert KOREA_THEATER_GAZETTEER["온천"].precision == "representative"

    # Every other entry has an empty tuple, i.e. no English-label escape hatch.
    for name, entry in KOREA_THEATER_GAZETTEER.items():
        if name not in approved:
            assert entry.approved_en_labels == (), f"{name} carries unapproved en labels"


def test_b_triple_prime_1_en_label_match_requires_exact_approved_literal() -> None:
    """B'''-1: an en label can only satisfy the verifier via an exact `approved_en_labels` member."""
    verify = _load_wikidata_verify_module()

    # 1. An entry with an EMPTY approved_en_labels can never pass on its English label,
    #    even when that label is obviously the right place.
    dongchangri = KOREA_THEATER_GAZETTEER["동창리"]
    assert dongchangri.approved_en_labels == ()
    matched, via = verify.labels_match(dongchangri, "동창리", None, "Sohae Satellite Launching Station")
    assert matched is False
    assert via == "none"

    # 2. The approved entries pass only on the exact literal.
    yonpo = KOREA_THEATER_GAZETTEER["연포"]
    assert verify.labels_match(yonpo, "연포", None, "Yonpo Airfield") == (True, "approved_en_label")

    # 3. No case folding, no whitespace normalization, no partial match.
    for variant in ("yonpo airfield", "YONPO AIRFIELD", " Yonpo Airfield", "Yonpo Airfield ", "Yonpo", "Yonpo  Airfield"):
        assert verify.labels_match(yonpo, "연포", None, variant) == (False, "none"), variant

    # 4. A missing en label is not a match either.
    assert verify.labels_match(yonpo, "연포", None, None) == (False, "none")

    # 5. A ko label still wins on its own, independently of approved_en_labels.
    pyongyang = KOREA_THEATER_GAZETTEER["평양"]
    assert pyongyang.approved_en_labels == ()
    assert verify.labels_match(pyongyang, "평양", "평양시", "Pyongyang") == (True, "ko_label")


def test_b_triple_prime_1_report_records_how_each_entry_matched() -> None:
    """B'''-1: the committed report must show which evidence passed each entry."""
    import json
    from pathlib import Path

    report_path = (
        Path(__file__).resolve().parent.parent / "scripts" / "output" / "gazetteer_wikidata_verification.json"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    rows = {row["name"]: row for row in report["results"]}

    # The two approved entries passed via their approved English label, with no ko label at all.
    for name, label in (("연포", "Yonpo Airfield"), ("온천", "Onchon Air Base")):
        row = rows[name]
        assert row["verdict"] == "PASS", row
        assert row["label_match_via"] == "approved_en_label", row
        assert row["wikidata_label_ko"] is None, row
        assert row["wikidata_label_en"] == label, row
        assert row["approved_en_labels"] == [label], row
        assert row["distance_km"] <= row["tolerance_km"], row

    # Nothing else in the report leaned on an approved English label.
    via_en = sorted(name for name, row in rows.items() if row["label_match_via"] == "approved_en_label")
    assert via_en == ["연포", "온천"], via_en
