"""T19 Step 2: boilerplate scrubbing, 'None' handling and KST time formatting (Python + JS parity)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from war_alarm.pipeline.normalizer import (
    DISPLAY_NOISE_RULES,
    clean_and_normalize_text,
    scrub_display_noise,
    strip_boilerplate_sections,
)
import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.web.display import clean_display_text, display_value, format_kst
from war_alarm.web.router import templates

JS_PATH = Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "static" / "js" / "display_format.js"

# Real text observed in the SBS RSS feed (incidents #2692 / #2596 / #2036) and KISA notices (#2433).
SBS_NOTICE = (
    "ⓒ SBS & SBS i / RSS 피드는 개인 리더 이용 목적으로 허용 되어 있습니다. "
    "피드를 이용한 게시 등의 무단 복제는 금지 되어 있습니다. "
    "▶ SBS 뉴스 앱 다운로드 ▶ 뉴스에 지식을 담다 - 스브스프리미엄 앱 다운로드 "
    "ⓒ SBS & SBS i : 무단복제 및 재배포 금지 "
)
SBS_BODY = "오늘 아침 난데없이 경북 울릉군에 경계경보가 발령됐습니다. 러시아 군용기들이 방공식별구역에 진입했습니다."
SBS_CREDITS = "'SBS '를 정확히 밝혀주시기 바랍니다. ■ ■ 진행 : 김종원, 윤태진 앵커 '를 정확히 밝혀주시기 바랍니다. 저작권은 SBS에 있습니다"
KISA_RAW = (
    r"□ 개요 o ConnectWise社는 자사 제품에서 발생하는 취약점을 해결한 보안 업데이트 발표 \[1\] "
    r"o 영향을 받는 버전을 사용 중인 사용자는 해결 방안에 따라 최신 버전으로 업데이트 권고 "
    r"□ 설명 o ConnectWise ScreenConnect에서 발생하는 Missing Authorization 취약점(CVE-2026-84869) \[1\]\[2\]"
)

NOISE_FIXTURES = [
    SBS_NOTICE + SBS_BODY,
    SBS_NOTICE + SBS_CREDITS,
    KISA_RAW,
    "정상 문장입니다. 저작권은 중요하다는 취지의 기사. © 2026 Example Corp. All rights reserved.",
    "The o ring seal failed (a) o test",
    "",
]


def test_sbs_rss_notice_and_promos_are_removed():
    cleaned = scrub_display_noise(SBS_NOTICE + SBS_BODY)
    assert cleaned == SBS_BODY
    for needle in ("RSS 피드는 개인 리더", "ⓒ", "앱 다운로드", "무단복제", "재배포 금지"):
        assert needle not in cleaned


def test_sbs_credit_lines_are_removed_but_content_survives():
    cleaned = scrub_display_noise(SBS_NOTICE + SBS_CREDITS)
    assert "정확히 밝혀주시기" not in cleaned
    assert "저작권은 SBS에 있습니다" not in cleaned
    assert "김종원, 윤태진 앵커" in cleaned


def test_markdown_escapes_footnotes_and_kisa_bullets_are_tidied():
    cleaned = scrub_display_noise(KISA_RAW)
    assert "\\[" not in cleaned and "\\]" not in cleaned
    assert "[1]" not in cleaned and "[2]" not in cleaned
    assert "□" not in cleaned
    assert cleaned.startswith("개요 · ConnectWise社는")
    assert "설명 · ConnectWise ScreenConnect" in cleaned
    assert "CVE-2026-84869" in cleaned


def test_bullet_rule_needs_kisa_marker_and_plain_text_is_untouched():
    plain = "정상 문장입니다. © 2026 Example Corp. All rights reserved."
    assert scrub_display_noise(plain) == plain
    assert scrub_display_noise("The o ring seal failed (a) o test") == "The o ring seal failed (a) o test"
    assert scrub_display_noise(None) == "" and scrub_display_noise("") == ""


@pytest.mark.parametrize("fixture", NOISE_FIXTURES)
def test_scrub_is_idempotent(fixture: str):
    once = scrub_display_noise(fixture)
    assert scrub_display_noise(once) == once


def test_ingest_path_strips_notice_before_headers():
    body = clean_and_normalize_text(SBS_NOTICE + SBS_BODY)
    assert strip_boilerplate_sections(body) == SBS_BODY
    # Existing behaviour is preserved: [관련기사] blocks are still cut.
    assert strip_boilerplate_sections(f"{SBS_BODY}\n[관련기사]\n다른 기사 제목") == SBS_BODY


def test_jinja_filters_registered_and_never_print_none():
    env = templates.env
    for name in ("display_text", "display_value", "kst_time"):
        assert name in env.filters
    render = lambda src, **ctx: env.from_string(src).render(**ctx)  # noqa: E731
    assert render("{{ v|display_value }}", v=None) == "미상"
    assert render("{{ v|display_value }}", v="None") == "미상"
    assert render("{{ v|display_value }}") == "미상"  # undefined
    assert render("{{ v|display_value }}", v="울릉도") == "울릉도"
    assert render("{{ v|display_text }}", v=SBS_NOTICE + SBS_BODY) == SBS_BODY
    assert render("{{ v|kst_time }}", v=None) == "미상"


NOW = datetime(2026, 11, 24, 10, 30, tzinfo=timezone.utc)
TIME_CASES = [
    ("2026-11-24T07:24:36.331912+00:00", "3시간 전 · 11/24 16:24 KST"),
    ("2026-11-24T10:29:50+00:00", "방금 전 · 11/24 19:29 KST"),
    ("2026-11-24T10:00:00Z", "30분 전 · 11/24 19:00 KST"),
    ("2026-11-22T15:30:00+00:00", "1일 전 · 11/23 00:30 KST"),
    ("2026-11-24T07:24:36", "3시간 전 · 11/24 16:24 KST"),  # naive == UTC
    ("2025-12-31T16:00:00+00:00", "327일 전 · 01/01 01:00 KST"),  # KST is already 2026: year omitted
    ("2025-01-01T00:00:00+00:00", "692일 전 · 2025/01/01 09:00 KST"),
    ("2026-11-24T11:00:00+00:00", "방금 전 · 11/24 20:00 KST"),  # future clock skew
    (None, "미상"),
    ("", "미상"),
    ("not-a-date", "미상"),
]


@pytest.mark.parametrize(("raw", "expected"), TIME_CASES)
def test_format_kst(raw, expected):
    assert format_kst(raw, now=NOW) == expected


def test_format_kst_accepts_datetime_objects():
    assert format_kst(datetime(2026, 11, 24, 7, 24, tzinfo=timezone.utc), now=NOW) == "3시간 전 · 11/24 16:24 KST"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS parity check")
def test_javascript_twin_matches_python_for_text_value_and_time():
    payload = {
        "rules": [list(rule) for rule in DISPLAY_NOISE_RULES],
        "texts": NOISE_FIXTURES,
        "values": [None, "None", "", "null", "울릉도", 0],
        "times": [raw for raw, _ in TIME_CASES],
        "nowMs": int(NOW.timestamp() * 1000),
    }
    script = (
        "const d=require(process.argv[1]);const p=JSON.parse(process.argv[2]);"
        "d.setNoiseRules(p.rules);"
        "console.log(JSON.stringify({"
        "texts:p.texts.map(t=>d.cleanDisplayText(t)),"
        "values:p.values.map(v=>d.displayValue(v)),"
        "times:p.times.map(t=>d.formatKst(t,p.nowMs))}));"
    )
    out = subprocess.run(
        ["node", "-e", script, str(JS_PATH), json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    js = json.loads(out.stdout)
    assert js["texts"] == [clean_display_text(t) for t in payload["texts"]]
    assert js["values"] == [display_value(v) for v in payload["values"]]
    assert js["times"] == [format_kst(t, now=NOW) for t in payload["times"]]
