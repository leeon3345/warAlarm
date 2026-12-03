"""T28B Step 4: the shared "근거 보기" dialog in real browsers (Chromium + WebKit).

Runs the production ``evidence_modal.js`` + ``dashboard.css`` against a tiny static page, so no database or
server is needed. Skipped when Playwright or a browser binary is missing (Playwright is a dev dependency).
"""

from __future__ import annotations

from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "war_alarm" / "web" / "static"

PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="{css}"></head><body>
<main id="cards">
  <div id="card-a"><button type="button" id="open-a" data-ev-open="sig:a">근거 보기</button></div>
  <button type="button" id="open-b" data-ev-open="sig:b">근거 보기</button>
  <button type="button" id="chip" data-tension-ev="news">뉴스</button>
</main>
<script src="{js}"></script>
<script>
  const M = window.WarAlarmEvidenceModal;
  const store = {{
    "sig:a": ["A 근거", "<div class='ev-body'><a href='/x'>링크 A</a></div>"],
    "sig:b": ["B 근거", "<div class='ev-body'>본문 B</div>"],
    "tension:news": ["뉴스 · 평소", "<div class='ev-body'>뉴스 본문</div>"],
  }};
  document.addEventListener("click", (e) => {{
    const t = e.target.closest("[data-ev-open],[data-tension-ev]");
    if (!t) return;
    const key = t.dataset.evOpen || ("tension:" + t.dataset.tensionEv);
    M.open({{ key, title: store[key][0], html: store[key][1], trigger: t }});
  }});
  window.rerenderCards = () => {{
    // the dashboard rebuilds its cards on every refresh: the opener node is replaced
    document.getElementById("card-a").innerHTML = '<button type="button" id="open-a" data-ev-open="sig:a">근거 보기</button>';
  }};
</script></body></html>
"""


@pytest.fixture(scope="module")
def page_url(tmp_path_factory) -> str:
    d = tmp_path_factory.mktemp("evmodal")
    f = d / "index.html"
    f.write_text(
        PAGE.format(css=(STATIC / "css" / "dashboard.css").as_uri(), js=(STATIC / "js" / "evidence_modal.js").as_uri()),
        encoding="utf-8",
    )
    return f.as_uri()


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


@pytest.fixture(params=["chromium", "webkit"])
def page(request, pw):
    try:
        browser = getattr(pw, request.param).launch()
    except Exception as exc:  # browser binary not installed
        pytest.skip(f"{request.param} is not installed: {exc}")
    ctx = browser.new_context(viewport={"width": 1100, "height": 800})
    pg = ctx.new_page()
    try:
        yield pg
    finally:
        browser.close()


def _active_id(pg) -> str:
    return pg.evaluate("document.activeElement && document.activeElement.id")


def test_open_sets_dialog_semantics_and_moves_focus_inside(page, page_url):
    page.goto(page_url)
    page.click("#open-a")
    dlg = page.locator("#ev-modal [role=dialog]")
    assert dlg.is_visible()
    assert dlg.get_attribute("aria-modal") == "true"
    title_id = dlg.get_attribute("aria-labelledby")
    assert page.locator(f"#{title_id}").inner_text() == "A 근거"
    assert page.evaluate("document.getElementById('ev-modal').contains(document.activeElement)")


@pytest.mark.parametrize("closer", ["escape", "outside", "button"])
def test_closes_and_returns_focus_to_opener(page, page_url, closer):
    page.goto(page_url)
    page.click("#open-a")
    assert page.locator("#ev-modal").is_visible()
    if closer == "escape":
        page.keyboard.press("Escape")
    elif closer == "outside":
        page.mouse.click(5, 5)
    else:
        page.click(".ev-modal-close")
    assert page.locator("#ev-modal").is_hidden()
    assert _active_id(page) == "open-a"


def test_tab_focus_stays_trapped_inside_dialog(page, page_url):
    page.goto(page_url)
    page.click("#open-a")
    for _ in range(4):
        page.keyboard.press("Tab")
        assert page.evaluate("document.getElementById('ev-modal').contains(document.activeElement)")
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.getElementById('ev-modal').contains(document.activeElement)")


def test_only_one_dialog_at_a_time_and_tension_chip_shares_it(page, page_url):
    page.goto(page_url)
    page.click("#open-a")
    page.evaluate("document.getElementById('open-b').click()")
    assert page.locator("[role=dialog]").count() == 1
    assert page.locator("#ev-modal-title").inner_text() == "B 근거"
    page.evaluate("document.getElementById('chip').click()")
    assert page.locator("[role=dialog]").count() == 1
    assert page.locator("#ev-modal-title").inner_text() == "뉴스 · 평소"
    page.keyboard.press("Escape")
    assert page.locator("#ev-modal").is_hidden()
    assert page.evaluate("document.activeElement.id") == "chip"


def test_focus_returns_to_successor_when_cards_rerender_under_the_dialog(page, page_url):
    page.goto(page_url)
    page.click("#open-a")
    page.evaluate("window.rerenderCards()")  # opener node replaced while the dialog is open
    page.keyboard.press("Escape")
    assert _active_id(page) == "open-a"
    assert page.evaluate("document.getElementById('open-a').isConnected")


def test_bottom_sheet_on_narrow_viewport(page, page_url):
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(page_url)
    page.click("#open-a")
    box = page.locator("#ev-modal .ev-modal-panel").bounding_box()
    assert box is not None
    assert abs((box["y"] + box["height"]) - 800) < 2  # glued to the bottom edge
    assert box["width"] >= 388
