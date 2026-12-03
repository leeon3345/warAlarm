#!/usr/bin/env python3
"""Capture the T28B screens (Chromium + WebKit) from a running local server. Dev-only; never run against production.

Usage:
    WAR_ALARM_SHOT_ADMIN_PW=<password> python scripts/capture_t28b.py --base http://127.0.0.1:8041 [--out evidence/t28b]

Shots: global country ranking, the two analysis tabs, the evidence dialog (open), the six admin tabs.
A shot whose data does not exist is skipped and reported, never faked. The admin password comes from the environment
and is never printed or written; admin pages are scanned for secrets before they are photographed.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP = {"width": 1360, "height": 900}
SECRET_PATTERNS = (r"discord(app)?\.com/api/webhooks", r"AIza[0-9A-Za-z_-]{20,}", r"(?i)bearer\s+[A-Za-z0-9._-]{16,}", r"SECRET123", r"ABCDEF")
ADMIN_TABS = ("overview", "maperr", "success", "freshness", "ingest", "ai")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:8041")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "evidence/t28b")
    args = ap.parse_args()
    pw = os.environ.get("WAR_ALARM_SHOT_ADMIN_PW", "")
    args.out.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright

    skipped: list[str] = []
    with sync_playwright() as p:
        for engine in ("chromium", "webkit"):
            browser = getattr(p, engine).launch()

            def shot(page, name: str, full: bool = False, engine: str = engine) -> None:
                page.screenshot(path=str(args.out / f"{name}_{engine}.png"), full_page=full)
                print("saved", f"{name}_{engine}.png")

            ctx = browser.new_context(viewport=DESKTOP)
            page = ctx.new_page()
            # 1. global country ranking
            page.goto(f"{args.base}/?scope=global&window=7d", wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle", timeout=45000)
            page.wait_for_timeout(3000)
            card = page.locator("#country-risk-card")
            if card.count() and page.locator("#country-risk-body tr").count():
                card.scroll_into_view_if_needed()
                page.locator("#country-risk-body tr[data-cr-ids]").first.click()
                page.wait_for_timeout(1500)
                shot(page, "01_global_country_ranking")
            else:
                skipped.append(f"{engine}: country ranking has no rows")
            # 2. analysis tabs
            for tab in ("unlocated", "hybrid"):
                page.goto(f"{args.base}/?scope=global&window=7d", wait_until="domcontentloaded")
                page.wait_for_load_state("networkidle", timeout=45000)
                page.wait_for_timeout(2000)
                page.click(f"#tab-{tab}")
                page.wait_for_timeout(800)
                page.locator("#dashboard-tabs").scroll_into_view_if_needed()
                shot(page, f"02_tab_{tab}")
            # 3. evidence dialog
            page.goto(f"{args.base}/", wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle", timeout=45000)
            page.click("#tab-sensors")
            page.wait_for_timeout(2500)
            btn = page.locator(".ev-open-btn").first
            if btn.count():
                btn.click()
                page.wait_for_timeout(500)
                shot(page, "03_evidence_modal_open")
                page.keyboard.press("Escape")
            else:
                skipped.append(f"{engine}: no evidence button on the sensors tab")
            ctx.close()
            # 4. admin tabs
            actx = browser.new_context(viewport=DESKTOP, http_credentials={"username": "operator", "password": pw})
            apage = actx.new_page()
            apage.goto(f"{args.base}/admin", wait_until="domcontentloaded")
            apage.wait_for_load_state("networkidle", timeout=45000)
            body = apage.inner_text("body") + apage.content()
            if any(re.search(pat, body) for pat in SECRET_PATTERNS) or (pw and pw in body):
                skipped.append(f"{engine}: admin page matched a secret pattern; not photographed")
            else:
                for i, key in enumerate(ADMIN_TABS, start=1):
                    apage.goto(f"{args.base}/admin#{key}", wait_until="domcontentloaded")
                    apage.reload()
                    apage.wait_for_load_state("networkidle", timeout=45000)
                    apage.wait_for_timeout(600)
                    shot(apage, f"04_admin_{i}_{key}", full=True)
            actx.close()
            browser.close()
    for s in skipped:
        print("SKIPPED:", s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
