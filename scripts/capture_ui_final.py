#!/usr/bin/env python3
"""Capture the final local UI screenshots for the release report (T22 Step 1-B).

Setup (dev only): ``pip install playwright && python -m playwright install chromium``.

Usage:
    WAR_ALARM_SHOT_ADMIN_PW=<password> python scripts/capture_ui_final.py \
        --base http://127.0.0.1:8031 [--scratch http://127.0.0.1:8032] [--out evidence/ui_final]

Rules (T22 Step 1-B):
  * Only real data is photographed. A shot whose data does not exist is SKIPPED and reported, never faked.
  * The admin console (11) is photographed only after its page text was scanned for secrets (webhook URLs,
    tokens, the admin password); if anything matches, the shot is skipped and reported.
  * ``--scratch`` points to a second server whose database is a ``pg_dump`` copy on which
    ``war-alarm incidents recheck-corrections --apply`` was run; it is used ONLY for shot 04 because the real DB still
    holds the pre-0013 legacy corrections (``correction_kind`` NULL), which render as "정정 보도 있음".
The password is read from the environment and is never printed or written.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import sys
from urllib.request import urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP = {"width": 1440, "height": 900}
MOBILE = {"width": 375, "height": 812}
SECRET_PATTERNS = (
    r"hooks\.slack\.com",
    r"discord(app)?\.com/api/webhooks",
    r"api\.telegram\.org/bot",
    r"AIza[0-9A-Za-z_-]{20,}",
    r"\bsk-[A-Za-z0-9]{16,}",
    r"(?i)webhook[_ -]?url\s*[:=]\s*https?://",
    r"(?i)bearer\s+[A-Za-z0-9._-]{16,}",
)


def _wait_ready(page, settle_ms: int = 2500) -> None:
    page.wait_for_load_state("networkidle", timeout=45000)
    page.wait_for_timeout(settle_ms)


def _wait_map(page) -> int:
    # A missing tile is reported through the tile count below, so a timeout here is not fatal.
    with suppress(Exception):
        page.wait_for_function("document.querySelectorAll('.leaflet-tile-loaded').length > 0", timeout=20000)
    page.wait_for_timeout(1200)
    return page.evaluate("document.querySelectorAll('.leaflet-tile-loaded').length")


def _fresh_dashboard(page, base: str, query: str = "") -> int:
    page.goto(base + "/", wait_until="domcontentloaded")
    page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }")
    page.goto(f"{base}/{query}", wait_until="domcontentloaded")
    _wait_ready(page)
    return _wait_map(page)


def _open_tab(page, name: str) -> None:
    page.click(f'#dashboard-tabs [data-tab="{name}"]')
    page.wait_for_timeout(2500)


def _full_shot(page, path: Path) -> None:
    """Full-page capture from the top, so the sticky header is painted once, at the top."""
    page.evaluate("() => window.scrollTo(0, 0)")
    page.wait_for_timeout(400)
    page.screenshot(path=str(path), full_page=True)


def _element_shot(page, locator, path: Path, pad: int = 12) -> bool:
    locator.scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    box = locator.bounding_box()
    if not box:
        return False
    viewport = page.viewport_size or DESKTOP
    clip = {
        "x": max(box["x"] - pad, 0),
        "y": max(box["y"] - pad, 0),
        "width": min(box["width"] + 2 * pad, viewport["width"]),
        "height": box["height"] + 2 * pad,
    }
    page.screenshot(path=str(path), clip=clip)
    return True


def _find_card(page, selector: str, max_clicks: int = 12):
    """Return the first feed card matching `selector`, pressing 'load more' until found or exhausted."""
    for _ in range(max_clicks + 1):
        card = page.locator(selector).first
        if card.count():
            return card
        btn = page.locator("#incident-load-more-btn")
        if not btn.count() or not btn.is_visible() or btn.is_disabled():
            return None
        btn.click()
        page.wait_for_timeout(1200)
    return None


def _newest_incident_with_sensor_context(base: str) -> int | None:
    data = json.load(urlopen(f"{base}/api/v1/incidents?limit=40", timeout=20))  # noqa: S310 - local dev server
    for item in data["items"]:
        html = urlopen(f"{base}/incidents/{item['id']}", timeout=20).read().decode()  # noqa: S310
        if "sensor-context-table" in html:
            return int(item["id"])
    return None


def _basic_auth_header(password: str) -> dict[str, str]:
    token = base64.b64encode(f"operator:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def run(base: str, scratch: str | None, out: Path) -> int:
    from playwright.sync_api import sync_playwright

    out.mkdir(parents=True, exist_ok=True)
    report: list[tuple[str, str]] = []

    def note(name: str, status: str) -> None:
        report.append((name, status))
        print(f"[{status.split(':')[0].upper():7}] {name} {status.partition(':')[2]}".rstrip())

    password = os.environ.get("WAR_ALARM_SHOT_ADMIN_PW", "")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            ctx = browser.new_context(viewport=DESKTOP, locale="ko-KR")
            page = ctx.new_page()

            # 01 first screen (default 24h): map + KPI strip
            tiles = _fresh_dashboard(page, base)
            page.screenshot(path=str(out / "01_dashboard_first_screen.png"))
            note("01_dashboard_first_screen.png", f"ok: tiles={tiles}")

            # 02 3-day view, full page
            tiles = _fresh_dashboard(page, base, "?window=3d")
            _full_shot(page, out / "02_dashboard_72h_full.png")
            note("02_dashboard_72h_full.png", f"ok: tiles={tiles}")

            # 03 incident group expanded ("관련 보도 N건")
            fold = _find_card(page, ".incident-item:has(details.incident-group-fold)")
            if fold is None:
                note("03_incident_group_expanded.png", "skipped: no grouped incident in the 3-day feed")
            else:
                fold.locator("details.incident-group-fold").first.evaluate("el => { el.open = true; }")
                _element_shot(page, fold, out / "03_incident_group_expanded.png")
                note("03_incident_group_expanded.png", "ok")

            # 04 correction badges: alert-text correction (scratch DB after recheck --apply) + legacy denial (real DB)
            if scratch:
                _fresh_dashboard(page, scratch, "?window=3d")
                card = _find_card(page, '.incident-item:has(.badge-correction[data-correction-kind="alert_misfire"])')
                if card is None:
                    note("04_correction_badges.png", "skipped: no alert_misfire card in the scratch copy")
                else:
                    _element_shot(page, card, out / "04_correction_badges.png")
                    label = card.locator(".badge-correction").first.inner_text().strip()
                    note("04_correction_badges.png", f"ok: scratch-copy label={label!r}")
            else:
                note("04_correction_badges.png", "skipped: --scratch not given")
            _fresh_dashboard(page, base, "?window=3d")
            legacy = _find_card(page, ".incident-item:has(.badge-correction)")
            if legacy is None:
                note("04b_correction_badge_real_db.png", "skipped: no corrected card in the real DB 3-day feed")
            else:
                _element_shot(page, legacy, out / "04b_correction_badge_real_db.png")
                kind = legacy.locator(".badge-correction").first.get_attribute("data-correction-kind")
                note("04b_correction_badge_real_db.png", f"ok: real-db kind attr={kind!r}")

            # 05 AI dissent card (the card shows ONE status chip: dissent outranks "운영자 확인 필요")
            # The known dissent incident is a global-theater CAUTION, so look at the global scope (then everything).
            card = None
            for scope_query in ("?window=7d&scope=global", "?window=7d&scope=all&include_low=true&include_info=true"):
                _fresh_dashboard(page, base, scope_query)
                card = _find_card(page, ".incident-item:has(.meta-status-dissent)", max_clicks=25)
                if card is not None:
                    break
            if card is None:
                note("05_ai_dissent_review.png", "skipped: no AI-dissent incident in the 7-day feed (no fake data)")
            else:
                _element_shot(page, card, out / "05_ai_dissent_review.png")
                note("05_ai_dissent_review.png", "ok")
            _fresh_dashboard(page, base, "?window=7d")
            review = _find_card(page, ".incident-item:has(.meta-status-review)", max_clicks=25)
            if review is None:
                note("05b_operator_review.png", "skipped: no operator-review card in the 7-day feed")
            else:
                _element_shot(page, review, out / "05b_operator_review.png")
                note("05b_operator_review.png", "ok")

            # 06 incident detail with before/after sensor context
            incident_id = _newest_incident_with_sensor_context(base)
            if incident_id is None:
                note("06_incident_detail_sensor_context.png", "skipped: no incident renders the sensor-context table")
            else:
                page.goto(f"{base}/incidents/{incident_id}", wait_until="domcontentloaded")
                _wait_ready(page, 1500)
                _full_shot(page, out / "06_incident_detail_sensor_context.png")
                note("06_incident_detail_sensor_context.png", f"ok: incident #{incident_id}")

            # 07 sensor tab with the GPS-jamming index, 08 analysis tab with the maritime cards
            _fresh_dashboard(page, base)
            _open_tab(page, "sensors")
            _full_shot(page, out / "07_sensor_tab_gps_jamming.png")
            note("07_sensor_tab_gps_jamming.png", "ok")
            _open_tab(page, "analysis")
            page.wait_for_timeout(3000)
            _full_shot(page, out / "08_analysis_maritime.png")
            note("08_analysis_maritime.png", "ok")

            # 09 /about desktop + mobile
            page.goto(f"{base}/about", wait_until="domcontentloaded")
            _wait_ready(page, 1500)
            _full_shot(page, out / "09_about_1440.png")
            note("09_about_1440.png", "ok")
            mobile = browser.new_context(viewport=MOBILE, locale="ko-KR", is_mobile=True, device_scale_factor=2)
            mpage = mobile.new_page()
            mpage.goto(f"{base}/about", wait_until="domcontentloaded")
            _wait_ready(mpage, 1500)
            _full_shot(mpage, out / "10_about_375.png")
            mobile.close()
            note("10_about_375.png", "ok")

            # 11 admin console: authenticate, scan the text for secrets BEFORE photographing
            if not password:
                note("11_admin_console.png", "skipped: WAR_ALARM_SHOT_ADMIN_PW not set")
            else:
                actx = browser.new_context(
                    viewport=DESKTOP, locale="ko-KR", extra_http_headers=_basic_auth_header(password)
                )
                apage = actx.new_page()
                resp = apage.goto(f"{base}/admin", wait_until="domcontentloaded")
                _wait_ready(apage, 1500)
                if resp is None or resp.status != 200:
                    note("11_admin_console.png", f"skipped: /admin returned {resp.status if resp else 'no response'}")
                else:
                    text = apage.content()
                    hits = [p for p in SECRET_PATTERNS if re.search(p, text)]
                    if password in text:
                        hits.append("admin password present in page")
                    if hits:
                        note("11_admin_console.png", f"skipped: secret-like content on page ({len(hits)} pattern(s))")
                    else:
                        _full_shot(apage, out / "11_admin_console.png")
                        note("11_admin_console.png", "ok: secret scan clean")
                actx.close()
        finally:
            browser.close()

    skipped = [n for n, s in report if s.startswith("skipped")]
    print(f"\n{len(report) - len(skipped)} captured, {len(skipped)} skipped")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://127.0.0.1:8031")
    parser.add_argument("--scratch", default=None, help="server on the recheck-applied scratch DB copy (shot 04 only)")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "evidence" / "ui_final")
    args = parser.parse_args(argv)
    try:
        return run(args.base.rstrip("/"), args.scratch.rstrip("/") if args.scratch else None, args.out)
    except ImportError:
        print("playwright is not installed: pip install playwright && python -m playwright install chromium")
        return 2


if __name__ == "__main__":
    sys.exit(main())
