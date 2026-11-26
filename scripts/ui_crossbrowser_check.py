#!/usr/bin/env python3
"""Cross-browser UI check for WarAlarm (T21 Step 2): Chromium + WebKit (the Safari engine).

Setup (dev only, never in the runtime image):
    pip install playwright && python -m playwright install chromium webkit

Usage:
    python scripts/ui_crossbrowser_check.py [BASE_URL]        # default http://127.0.0.1:8020

For every engine x page x viewport it checks:
  1. map container >= 300px high and >= 1 loaded tile (dashboard, Korea and global scope)
  2. no text-bearing element whose content overflows its box while `overflow` is hidden/clip. Intentional multi-line
     truncation (`-webkit-line-clamp`) and the Leaflet map viewport are the only exemptions; single-line ellipsis is still checked vertically, because
     a too-small line box is exactly what clipped KPI labels in Safari.
  3. zero console errors / uncaught page errors
  4. zero external requests other than OSM tiles
Screenshots go to evidence/ui_t21/<engine>_<page>_<viewport>.png. Exit code 1 if any check fails, 2 if the setup is
missing (playwright, browsers, server).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "http://127.0.0.1:8020"
DEFAULT_OUT = REPO_ROOT / "evidence" / "ui_t21"
ENGINES = ("chromium", "webkit")
VIEWPORTS = {"1440x900": (1440, 900), "375x812": (375, 812)}
OSM_TILE_RE = re.compile(r"^https://[a-c]?\.?tile\.openstreetmap\.org/")
MIN_MAP_HEIGHT = 300
SETTLE_MS = 1500

# Runs inside the page: list text-bearing elements that clip their own content.
CLIPPED_JS = """
() => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    const clips = ['hidden', 'clip'];
    if (!clips.includes(cs.overflowY) && !clips.includes(cs.overflow)) continue;
    if (!el.getClientRects().length || el.clientHeight === 0) continue;
    const hasText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    const hasTextDescendant = (el.textContent || '').trim().length > 0;
    if (!hasText && !hasTextDescendant) continue;
    if (cs.webkitLineClamp && cs.webkitLineClamp !== 'none') continue;
    if (el.closest('.leaflet-container')) continue;  // the map viewport clips its panes by design
    if (el.scrollHeight > el.clientHeight + 1) {
      const cls = (typeof el.className === 'string' ? el.className : '').trim().split(/\\s+/).filter(Boolean).slice(0, 2).join('.');
      out.push({
        el: el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (cls ? '.' + cls : ''),
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
        text: (el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
      });
    }
  }
  return out;
}
"""

MAP_JS = """
() => {
  const map = document.querySelector('#situation-map');
  return {
    height: map ? Math.round(map.getBoundingClientRect().height) : 0,
    tiles: document.querySelectorAll('.leaflet-tile-loaded').length,
  };
}
"""


def _latest_incident_id(base_url: str) -> int | None:
    try:
        with urlopen(f"{base_url}/api/v1/incidents?window_hours=720&scope=all&limit=1", timeout=15) as resp:  # noqa: S310
            items = json.load(resp).get("items") or []
    except (URLError, OSError, ValueError):
        return None
    return int(items[0]["id"]) if items else None


def _is_allowed_external(url: str, base_origin: str) -> bool:
    if url.startswith(("data:", "blob:", "about:")):
        return True
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" == base_origin:
        return True
    return OSM_TILE_RE.match(url) is not None


def run_checks(base_url: str, out_dir: Path, engines: tuple[str, ...]) -> list[dict]:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed. Run: pip install playwright && python -m playwright install chromium webkit", file=sys.stderr)
        raise SystemExit(2) from None

    base_url = base_url.rstrip("/")
    parts = urlsplit(base_url)
    base_origin = f"{parts.scheme}://{parts.netloc}"
    incident_id = _latest_incident_id(base_url)
    pages: list[tuple[str, str]] = [("dashboard", "/"), ("dashboard-global", "/?scope=global")]
    if incident_id is not None:
        pages.append(("incident", f"/incidents/{incident_id}"))
    else:
        print("[WARN] no incident found via the API: the incident detail page is not checked", file=sys.stderr)
    pages.append(("about", "/about"))

    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    with sync_playwright() as pw:
        for engine in engines:
            try:
                browser = getattr(pw, engine).launch()
            except PlaywrightError as exc:
                print(f"[{engine}] cannot launch ({exc}). Run: python -m playwright install {engine}", file=sys.stderr)
                raise SystemExit(2) from None
            for page_name, path in pages:
                for vp_name, (width, height) in VIEWPORTS.items():
                    context = browser.new_context(viewport={"width": width, "height": height})
                    page = context.new_page()
                    console_errors: list[str] = []
                    external: list[str] = []
                    page.on("console", lambda m, sink=console_errors: sink.append(m.text[:140]) if m.type == "error" else None)
                    page.on("pageerror", lambda e, sink=console_errors: sink.append(f"pageerror: {str(e)[:140]}"))
                    page.on("request", lambda r, sink=external: sink.append(r.url[:140]) if not _is_allowed_external(r.url, base_origin) else None)
                    row = {"engine": engine, "page": page_name, "viewport": vp_name, "failures": []}
                    try:
                        response = page.goto(f"{base_url}{path}", wait_until="load", timeout=30000)
                        if response is None or response.status >= 400:
                            row["failures"].append(f"http {response.status if response else 'none'}")
                        try:
                            page.wait_for_load_state("networkidle", timeout=20000)
                        except PlaywrightError:
                            pass  # long-polling / slow tiles: the explicit waits below decide
                        if page_name.startswith("dashboard"):
                            try:
                                page.wait_for_selector(".leaflet-tile-loaded", timeout=20000)
                            except PlaywrightError:
                                pass
                        page.wait_for_timeout(SETTLE_MS)

                        clipped = list(page.evaluate(CLIPPED_JS))
                        if page_name.startswith("dashboard"):
                            map_info = page.evaluate(MAP_JS)
                            row["map"] = f"{map_info['height']}px/{map_info['tiles']}t"
                            if map_info["height"] < MIN_MAP_HEIGHT:
                                row["failures"].append(f"map height {map_info['height']}px < {MIN_MAP_HEIGHT}")
                            if map_info["tiles"] < 1:
                                row["failures"].append("no .leaflet-tile-loaded")
                            # The other tabs are hidden at load: open each one and check what it reveals.
                            tabs = page.query_selector_all('#dashboard-tabs [role="tab"]')
                            if not tabs:
                                row["failures"].append("dashboard tabs not found")
                            for tab in tabs:
                                if tab.get_attribute("aria-selected") == "true":
                                    continue
                                tab.click()
                                page.wait_for_timeout(600)
                                clipped += page.evaluate(CLIPPED_JS)
                            if tabs:
                                tabs[0].click()  # back to the feed for the screenshot
                                page.wait_for_timeout(300)
                        seen: set[str] = set()
                        unique = [c for c in clipped if not (f"{c['el']}|{c['text']}" in seen or seen.add(f"{c['el']}|{c['text']}"))]
                        row["clipped"] = unique
                        if unique:
                            row["failures"].append(f"{len(unique)} clipped element(s)")
                        if console_errors:
                            row["failures"].append(f"{len(console_errors)} console error(s)")
                        row["console_errors"] = console_errors
                        if external:
                            row["failures"].append(f"{len(set(external))} external request(s)")
                        row["external"] = sorted(set(external))
                        page.screenshot(path=str(out_dir / f"{engine}_{page_name}_{vp_name}.png"), full_page=True)
                    except PlaywrightError as exc:
                        row["failures"].append(f"playwright error: {str(exc)[:120]}")
                    finally:
                        context.close()
                    rows.append(row)
            browser.close()
    return rows


def print_table(rows: list[dict]) -> None:
    header = f"{'engine':<9}{'page':<17}{'viewport':<10}{'map':<11}{'clipped':>8}{'console':>8}{'external':>9}  result"
    print(header)
    print("-" * len(header))
    for row in rows:
        result = "PASS" if not row["failures"] else "FAIL: " + "; ".join(row["failures"])
        print(
            f"{row['engine']:<9}{row['page']:<17}{row['viewport']:<10}{row.get('map', '-'):<11}"
            f"{len(row.get('clipped', [])):>8}{len(row.get('console_errors', [])):>8}{len(row.get('external', [])):>9}  {result}"
        )
    for row in rows:
        label = f"{row['engine']}/{row['page']}/{row['viewport']}"
        for item in row.get("clipped", []):
            print(f"  clipped  [{label}] {item['el']} scrollHeight={item['scrollHeight']} clientHeight={item['clientHeight']} '{item['text']}'")
        for msg in row.get("console_errors", []):
            print(f"  console  [{label}] {msg}")
        for url in row.get("external", []):
            print(f"  external [{label}] {url}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help=f"base URL (default {DEFAULT_URL})")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="screenshot directory (default evidence/ui_t21)")
    parser.add_argument("--engine", action="append", choices=ENGINES, help="limit to one engine (repeatable)")
    args = parser.parse_args(argv)

    try:
        with urlopen(f"{args.url.rstrip('/')}/health/live", timeout=10) as resp:  # noqa: S310
            resp.read(1)
    except (URLError, OSError) as exc:
        print(f"server not reachable at {args.url}: {exc}", file=sys.stderr)
        return 2

    rows = run_checks(args.url, args.out, tuple(args.engine or ENGINES))
    print_table(rows)
    failed = [r for r in rows if r["failures"]]
    print(f"\n{len(rows) - len(failed)}/{len(rows)} combinations passed; screenshots in {args.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
