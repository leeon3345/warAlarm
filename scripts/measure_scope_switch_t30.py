#!/usr/bin/env python3
"""T30: measure 한반도 <-> 글로벌 switch times in a real browser against a running server.

    python scripts/measure_scope_switch_t30.py --base http://127.0.0.1:8030 [--out evidence/t30/scope_switch_browser.txt]

Setup (dev only): ``pip install playwright && python -m playwright install chromium``. Read-only (GET requests only).

Each visit is a fresh navigation in ONE browser tab (sessionStorage carries the stale-while-revalidate cache over, as it does for a
real user clicking the scope pills). For every card it reports where the first paint came from (``cache`` = the stored copy of the
previous visit, ``network`` = the response of this visit) and when, in milliseconds since the navigation started; ``fresh`` is when
the revalidated answer was drawn. Map tiles are blocked so the numbers do not depend on a third-party tile server.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import statistics

KINDS = ("tension", "country-risk", "tension-history", "signals", "map")


def visit(page, url: str) -> dict:
    page.goto(url, wait_until="domcontentloaded")
    nav = page.evaluate(
        "(() => { const n = performance.getEntriesByType('navigation')[0]; "
        "return {ttfb: n.responseStart, html_done: n.responseEnd, dcl: n.domContentLoadedEventEnd}; })()"
    )
    page.wait_for_function(
        "window.WarAlarmScopeCache && ['tension','country-risk'].some(k => window.WarAlarmScopeCache.marks[k] && window.WarAlarmScopeCache.marks[k].fresh)",
        timeout=60000,
    )
    page.wait_for_function(
        "window.WarAlarmScopeCache.marks.map && window.WarAlarmScopeCache.marks.map.fresh", timeout=60000
    )
    marks = page.evaluate("JSON.parse(JSON.stringify(window.WarAlarmScopeCache.marks))")
    return {"nav": nav, "marks": marks}


def fmt(v) -> str:
    return "-" if v is None else f"{v:7.0f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8030")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--window", default="7d")
    ap.add_argument("--rounds", type=int, default=3, help="number of korea->global->korea->global cycles after the cold visit")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    lines: list[str] = []

    def emit(text: str = "") -> None:
        print(text)
        lines.append(text)

    q = f"?window={args.window}&scope="
    emit(f"# T30 scope-switch measurement  base={args.base} window={args.window}  (ms since navigation start)")
    emit(f"{'visit':34s} {'html':>7s} {'dcl':>7s}  " + "  ".join(f"{k[:12]:>12s}" for k in KINDS))
    results: dict[str, list[dict]] = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)  # Playwright evaluates strings
        page = ctx.new_page()
        page.route("**/*tile.openstreetmap.org/**", lambda r: r.abort())

        def run(label: str, scope: str) -> None:
            r = visit(page, f"{args.base}/{q}{scope}")
            results.setdefault(label, []).append(r)
            cells = []
            for k in KINDS:
                m = r["marks"].get(k)
                if not m:
                    cells.append(f"{'n/a':>12s}")
                    continue
                src = "C" if m["source"] == "cache" else "N"
                fresh = (m.get("fresh") or {}).get("at")
                cells.append(f"{src} {m['at']:4.0f}/{fresh or 0:4.0f}".rjust(12))
            emit(f"{label:34s} {fmt(r['nav']['html_done'])} {fmt(r['nav']['dcl'])}  " + "  ".join(cells))

        run("cold: korea (nothing stored)", "korea_impact")
        page.wait_for_timeout(6000)  # idle prefetch of the other scope
        run("1st switch: korea -> global", "global")
        page.wait_for_timeout(6000)
        for _round in range(args.rounds):
            run("2nd+ switch: global -> korea", "korea_impact")
            page.wait_for_timeout(1500)
            run("2nd+ switch: korea -> global", "global")
            page.wait_for_timeout(1500)
        browser.close()

    emit("")
    emit("# legend: C = first paint from the stored copy of the previous visit, N = from this visit's network answer;")
    emit("#         value = first paint / revalidated paint (ms since navigation start)")
    emit("")
    emit("# first-paint summary (median of the 2nd+ switches), ms since navigation start")
    for label in ("2nd+ switch: global -> korea", "2nd+ switch: korea -> global"):
        rs = results.get(label, [])
        for k in KINDS:
            vals = [r["marks"][k]["at"] for r in rs if r["marks"].get(k) and r["marks"][k]["source"] == "cache"]
            n = len([r for r in rs if r["marks"].get(k)])
            if vals:
                emit(f"  {label:32s} {k:16s} cache first paint median {statistics.median(vals):6.0f} ms ({len(vals)}/{n} visits)")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
