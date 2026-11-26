"""T21 Step 1-A: OSM tile policy compliance (Referrer-Policy, configurable tile provider, CSP)."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import REFERRER_POLICY, create_app, map_tile_csp_source
from war_alarm.config import Settings
from war_alarm.db.base import Base

DASHBOARD_TEMPLATE = Path(__file__).resolve().parents[1] / "src/war_alarm/web/templates/dashboard.html"


@pytest.fixture
def sqlite_engine():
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


async def _get_dashboard(engine, **settings_kwargs):
    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        **settings_kwargs,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            return await client.get("/")


def test_referrer_policy_constant_is_osm_compatible() -> None:
    assert REFERRER_POLICY == "strict-origin-when-cross-origin"
    assert REFERRER_POLICY != "no-referrer"


def test_dashboard_template_tilelayer_sets_referrer_policy_and_no_hardcoded_tile_host() -> None:
    html = DASHBOARD_TEMPLATE.read_text(encoding="utf-8")
    assert "L.tileLayer(" in html
    assert 'referrerPolicy: "strict-origin-when-cross-origin"' in html
    assert "tile.openstreetmap.org" not in html  # URL comes from WAR_ALARM_MAP_TILE_URL


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", "https://*.tile.openstreetmap.org"),
        ("https://tiles.example.com/{z}/{x}/{y}.png", "https://tiles.example.com"),
        ("https://tiles.example.com:8443/{z}/{x}/{y}.png", "https://tiles.example.com:8443"),
    ],
)
def test_map_tile_csp_source(url: str, expected: str) -> None:
    assert map_tile_csp_source(url) == expected


@pytest.mark.parametrize("bad", ["", "ftp://x/{z}", "javascript:alert(1)", "//tiles.example.com/{z}"])
def test_map_tile_csp_source_rejects_non_http(bad: str) -> None:
    with pytest.raises(ValueError):
        map_tile_csp_source(bad)


@pytest.mark.anyio
async def test_default_dashboard_headers_and_tile_url(sqlite_engine) -> None:
    resp = await _get_dashboard(sqlite_engine)
    assert resp.status_code == 200
    assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    csp = resp.headers["content-security-policy"]
    assert "img-src 'self' data: blob: https://*.tile.openstreetmap.org" in csp
    assert "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" in resp.text
    assert "OpenStreetMap" in resp.text


@pytest.mark.anyio
async def test_custom_tile_provider_flows_into_template_and_csp(sqlite_engine) -> None:
    resp = await _get_dashboard(
        sqlite_engine,
        map_tile_url="https://tiles.example.org/{z}/{x}/{y}.png",
        map_tile_attribution="&copy; Example Maps",
    )
    assert resp.status_code == 200
    csp = resp.headers["content-security-policy"]
    assert "img-src 'self' data: blob: https://tiles.example.org" in csp
    assert "tile.openstreetmap.org" not in csp
    assert "https://tiles.example.org/{z}/{x}/{y}.png" in resp.text
    assert "Example Maps" in resp.text
