"""T21 Step 2: the cross-browser check script and its wiring (no browser is launched here)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location("ui_crossbrowser_check", ROOT / "scripts" / "ui_crossbrowser_check.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_script_imports_without_playwright_and_declares_both_engines_and_viewports() -> None:
    mod = _load_script()  # playwright is imported lazily: collecting tests must not need it
    assert mod.ENGINES == ("chromium", "webkit")
    assert set(mod.VIEWPORTS) == {"1440x900", "375x812"}
    assert mod.MIN_MAP_HEIGHT == 300


def test_external_request_policy_allows_only_same_origin_and_osm_tiles() -> None:
    mod = _load_script()
    origin = "http://127.0.0.1:8020"
    assert mod._is_allowed_external("http://127.0.0.1:8020/static/css/dashboard.css?v=abc", origin)
    assert mod._is_allowed_external("https://a.tile.openstreetmap.org/7/109/49.png", origin)
    assert mod._is_allowed_external("data:image/png;base64,AAAA", origin)
    assert not mod._is_allowed_external("https://unpkg.com/leaflet@1.9.4/dist/leaflet.js", origin)
    assert not mod._is_allowed_external("https://fonts.googleapis.com/css", origin)
    assert not mod._is_allowed_external("http://127.0.0.1:9999/x", origin)


def test_clip_detector_exempts_only_line_clamp_and_the_map_viewport() -> None:
    mod = _load_script()
    assert "webkitLineClamp" in mod.CLIPPED_JS
    assert "leaflet-container" in mod.CLIPPED_JS
    assert "scrollHeight > el.clientHeight + 1" in mod.CLIPPED_JS


def test_verify_all_runs_the_ui_check_only_when_opted_in() -> None:
    text = (ROOT / "scripts" / "verify_all.py").read_text(encoding="utf-8")
    assert 'os.environ.get("WAR_ALARM_UI_CHECK") == "1"' in text
    assert "ui_crossbrowser_check.py" in text


def test_playwright_is_a_dev_dependency_only() -> None:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(dep.startswith("playwright") for dep in meta["project"]["optional-dependencies"]["dev"])
    assert not any("playwright" in dep for dep in meta["project"]["dependencies"])
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"playwright", dockerfile, re.IGNORECASE) is None


def test_kpi_card_has_no_fixed_height_or_clipping() -> None:
    css = (ROOT / "src/war_alarm/web/static/css/dashboard.css").read_text(encoding="utf-8")
    card = next(line for line in css.splitlines() if line.startswith(".kpi-card {"))
    assert "min-height: 96px" in card and "display: grid" in card and "gap: 4px" in card
    assert not re.search(r"(?<!min-)height:\s*96px", card)
    assert "overflow" not in card
    assert "font-variant-numeric: tabular-nums" in next(line for line in css.splitlines() if line.startswith(".kpi-value {"))
    assert "line-height: 1.35" in next(line for line in css.splitlines() if line.startswith(".kpi-label {"))
