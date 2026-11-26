"""T21 Step 1-B: content-hashed static URLs, revalidated /static, self-hosted Leaflet, no third-party script origin."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import re

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.web.static_assets import HASH_LENGTH, StaticUrlResolver

WEB_DIR = Path(__file__).resolve().parents[1] / "src/war_alarm/web"
TEMPLATES = sorted((WEB_DIR / "templates").glob("*.html"))
LEAFLET_DIR = WEB_DIR / "static/vendor/leaflet/1.9.4"

# The SRI values the template pinned while Leaflet came from unpkg: the vendored copy must be the same bytes.
LEAFLET_SRI = {
    "leaflet.js": "sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=",
    "leaflet.css": "sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=",
}


# ---------------------------------------------------------------------------
# Templates: no hand-written cache busters
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_templates_have_no_manual_cache_buster(template: Path) -> None:
    text = template.read_text(encoding="utf-8")
    assert re.search(r"\?v=", text) is None, f"{template.name}: use static_url(...) instead of a manual ?v="
    for match in re.finditer(r"""(?:src|href)=["'](/static/[^"']+)""", text):
        assert match.group(1).startswith("/static/img/"), f"{template.name}: {match.group(1)} bypasses static_url()"


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------
def test_resolver_hashes_content_and_follows_changes_only_in_watch_mode(tmp_path: Path) -> None:
    (tmp_path / "css").mkdir()
    css = tmp_path / "css" / "a.css"
    css.write_text("body{color:red}", encoding="utf-8")
    expected = hashlib.sha256(b"body{color:red}").hexdigest()[:HASH_LENGTH]

    prod = StaticUrlResolver(tmp_path, watch_mtime=False)
    dev = StaticUrlResolver(tmp_path, watch_mtime=True)
    assert prod("css/a.css") == f"/static/css/a.css?v={expected}"
    assert prod("/css/a.css") == dev("css/a.css")
    assert len(expected) == 10

    css.write_text("body{color:blue}", encoding="utf-8")
    import os

    os.utime(css, (css.stat().st_atime, css.stat().st_mtime + 5))  # coarse-mtime filesystems
    new_hash = hashlib.sha256(b"body{color:blue}").hexdigest()[:HASH_LENGTH]
    assert new_hash != expected
    assert dev("css/a.css") == f"/static/css/a.css?v={new_hash}", "development mode re-hashes an edited file"
    assert prod("css/a.css") == f"/static/css/a.css?v={expected}", "production keeps the startup value"


def test_resolver_warm_hashes_everything_and_survives_missing_or_escaping_paths(tmp_path: Path) -> None:
    (tmp_path / "x.js").write_text("1", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "y.js").write_text("2", encoding="utf-8")
    resolver = StaticUrlResolver(tmp_path)
    assert resolver.warm() == 2
    assert resolver("nope.js") == "/static/nope.js"  # no version, no crash
    assert "?v=" not in resolver("../../etc/passwd")


def test_real_static_files_get_a_version_in_templates() -> None:
    resolver = StaticUrlResolver(WEB_DIR / "static")
    for rel in ("css/dashboard.css", "js/dashboard.js", "js/dashboard_filters.js", "vendor/leaflet/1.9.4/leaflet.js"):
        assert re.fullmatch(rf"/static/{re.escape(rel)}\?v=[0-9a-f]{{10}}", resolver(rel)), rel


# ---------------------------------------------------------------------------
# Self-hosted Leaflet
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("name", "sri"), sorted(LEAFLET_SRI.items()))
def test_vendored_leaflet_is_byte_identical_to_the_previously_pinned_cdn_build(name: str, sri: str) -> None:
    digest = base64.b64encode(hashlib.sha256((LEAFLET_DIR / name).read_bytes()).digest()).decode()
    assert f"sha256-{digest}" == sri


def test_vendored_leaflet_ships_license_and_marker_images() -> None:
    assert "BSD 2-Clause" in (LEAFLET_DIR / "LICENSE").read_text(encoding="utf-8")
    for image in ("marker-icon.png", "marker-icon-2x.png", "marker-shadow.png", "layers.png", "layers-2x.png"):
        assert (LEAFLET_DIR / "images" / image).is_file(), image


def test_third_party_registers_leaflet_as_self_hosted() -> None:
    text = (WEB_DIR.parents[2] / "THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "BSD-2-Clause" in text and "web/static/vendor/leaflet/1.9.4" in text
    assert "unpkg.com/leaflet" not in text


# ---------------------------------------------------------------------------
# Served behaviour (SQLite app): CSP, /static revalidation, rendered links
# ---------------------------------------------------------------------------
@pytest.fixture
def app_engine():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


@pytest.mark.anyio
async def test_csp_has_no_third_party_script_origin_and_static_is_revalidated(app_engine) -> None:
    app = create_app(
        Settings(environment="testing", database_url="sqlite:///main.db", test_database_url="sqlite:///test_war_alarm.db")
    )
    app.state.engine = app_engine
    app.state.session_factory = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            page = await client.get("/")
            csp = page.headers["content-security-policy"]
            assert "unpkg.com" not in csp
            assert "script-src 'self' 'unsafe-inline';" in csp
            assert csp.count("https://") == 1, "the tile host is the only external origin left"
            assert "https://*.tile.openstreetmap.org" in csp
            assert "unpkg.com" not in page.text

            links = re.findall(r"""(?:src|href)=["'](/static/[^"']+\?v=[0-9a-f]{10})["']""", page.text)
            assert "/static/vendor/leaflet/1.9.4/leaflet.js" in "".join(links)
            assert any(link.startswith("/static/css/dashboard.css?v=") for link in links)

            asset = await client.get(links[0])
            assert asset.status_code == 200
            assert asset.headers["cache-control"] == "no-cache"
            etag = asset.headers.get("etag")
            assert etag, "StaticFiles must provide a validator so no-cache costs a 304, not a download"
            again = await client.get(links[0], headers={"If-None-Match": etag})
            assert again.status_code == 304
