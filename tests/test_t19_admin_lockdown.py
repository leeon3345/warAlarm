"""T19 Step 1: operator-only guard on preference writes, /admin and forced signal refresh."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api import deps as api_deps
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base

PW = "t19-correct-horse"
GOOD = ("operator", PW)
PUT_BODY = {
    "enabled": False,
    "scope": "korea_impact",
    "min_severity": "critical",
    "allowed_domains": [],
    "muted_keywords": ["secret-keyword"],
    "allow_single_source_high": False,
}


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
def sqlite_factory():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original in modified:
            col.type = original


@pytest.fixture(autouse=True)
def _reset_open_warning():
    api_deps._open_admin_warned = False
    yield
    api_deps._open_admin_warned = False


def _app(**overrides):
    return create_app(Settings(environment=overrides.pop("environment", "testing"), **overrides))


@pytest.mark.anyio
async def test_put_preferences_requires_credentials():
    app = _app(admin_password=PW)
    async with _client(app) as c:
        anon = await c.put("/api/v1/alerts/preferences", json=PUT_BODY)
        assert anon.status_code == 401
        assert anon.headers["www-authenticate"].startswith("Basic")
        assert anon.json()["code"] == "ADMIN_AUTH_REQUIRED"

        wrong_pw = await c.put("/api/v1/alerts/preferences", json=PUT_BODY, auth=("operator", "nope"))
        assert wrong_pw.status_code == 401
        wrong_user = await c.put("/api/v1/alerts/preferences", json=PUT_BODY, auth=("root", PW))
        assert wrong_user.status_code == 401
        # Non-ASCII credentials must not crash the constant-time comparison.
        weird = await c.put("/api/v1/alerts/preferences", json=PUT_BODY, auth=("오퍼레이터", "비밀"))
        assert weird.status_code == 401


@pytest.mark.anyio
async def test_put_preferences_succeeds_with_credentials_and_logs_audit(sqlite_factory, caplog):
    engine, factory = sqlite_factory
    app = _app(admin_password=PW)
    app.state.engine = engine
    app.state.session_factory = factory
    caplog.set_level(logging.WARNING, logger="war_alarm.api.v1.alerts")
    async with _client(app) as c:
        resp = await c.put("/api/v1/alerts/preferences", json=PUT_BODY, auth=GOOD)
        assert resp.status_code == 200
        assert resp.json()["min_severity"] == "critical"
        assert resp.json()["enabled"] is False
    audit = [r.getMessage() for r in caplog.records if "PREFS_CHANGED" in r.getMessage()]
    assert len(audit) == 1
    assert "by=operator" in audit[0] and "channel=default" in audit[0]
    assert PW not in audit[0]


@pytest.mark.anyio
async def test_get_preferences_stays_public_read_only(sqlite_factory):
    engine, factory = sqlite_factory
    app = _app(admin_password=PW)
    app.state.engine = engine
    app.state.session_factory = factory
    async with _client(app) as c:
        assert (await c.get("/api/v1/alerts/preferences")).status_code == 200


@pytest.mark.anyio
async def test_admin_page_requires_credentials():
    app = _app(admin_password=PW)
    async with _client(app) as c:
        assert (await c.get("/admin")).status_code == 401
        assert (await c.get("/admin", auth=("operator", "bad"))).status_code == 401


@pytest.mark.anyio
async def test_production_without_password_is_503_not_open():
    app = _app(environment="production")
    async with _client(app) as c:
        put = await c.put("/api/v1/alerts/preferences", json=PUT_BODY)
        assert put.status_code == 503
        assert put.json()["code"] == "ADMIN_NOT_CONFIGURED"
        assert (await c.get("/admin")).status_code == 503
        # Supplying arbitrary credentials must not bypass the missing configuration.
        assert (await c.get("/admin", auth=("operator", ""))).status_code == 503


@pytest.mark.anyio
async def test_non_production_without_password_stays_open_with_warning(sqlite_factory, caplog):
    engine, factory = sqlite_factory
    app = _app()
    app.state.engine = engine
    app.state.session_factory = factory
    caplog.set_level(logging.WARNING, logger="war_alarm.api.deps")
    async with _client(app) as c:
        assert (await c.put("/api/v1/alerts/preferences", json=PUT_BODY)).status_code == 200
        assert (await c.get("/admin")).status_code == 200
    assert sum("operator endpoints are OPEN" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("env_name", ["testing", "development"])
async def test_docs_exposed_outside_production(env_name):
    app = _app(environment=env_name)
    async with _client(app) as c:
        assert (await c.get("/openapi.json")).status_code == 200


@pytest.mark.anyio
async def test_docs_and_openapi_disabled_in_production():
    app = _app(environment="production", admin_password=PW)
    assert app.docs_url is None and app.openapi_url is None
    async with _client(app) as c:
        assert (await c.get("/docs")).status_code == 404
        assert (await c.get("/openapi.json")).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("auth", "expect_force"),
    [(None, False), (("operator", "bad"), False), (GOOD, True)],
)
async def test_signals_refresh_only_honoured_for_operator(monkeypatch, auth, expect_force):
    from war_alarm.api.v1 import status as status_mod

    calls: list[bool] = []

    def _fake_collect(**kwargs):
        calls.append(bool(kwargs.get("force_refresh")))
        return {
            "overall_level": "normal",
            "elevated_count": 0,
            "signals": [],
            "updated_at": "2026-11-24T00:00:00+00:00",
        }

    monkeypatch.setattr(status_mod, "collect_live_telemetry_signals", _fake_collect)
    app = _app(admin_password=PW)
    async with _client(app) as c:
        kwargs = {"auth": auth} if auth else {}
        resp = await c.get("/api/v1/status/signals?refresh=true", **kwargs)
        assert resp.status_code == 200
    assert calls == [expect_force]


@pytest.mark.anyio
async def test_signals_refresh_never_forced_when_password_unset(monkeypatch):
    """Even in dev (open admin), anonymous refresh must not hit external APIs."""
    from war_alarm.api.v1 import status as status_mod

    calls: list[bool] = []

    def _fake_collect(**kwargs):
        calls.append(bool(kwargs.get("force_refresh")))
        return {"overall_level": "normal", "elevated_count": 0, "signals": [], "updated_at": "x"}

    monkeypatch.setattr(status_mod, "collect_live_telemetry_signals", _fake_collect)
    app = _app()
    async with _client(app) as c:
        assert (await c.get("/api/v1/status/signals?refresh=true")).status_code == 200
    assert calls == [False]


# ---------------------------------------------------------------------------
# Static guards for the nginx / bootstrap hardening (behaviour was verified against a live nginx container)
# ---------------------------------------------------------------------------

_LB = Path(__file__).resolve().parents[1] / "deploy" / "ncp" / "lb-mon"


def test_nginx_conf_locks_operator_surfaces_and_rate_limits():
    conf = (_LB / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert re.search(r"limit_req_zone\s+\$api_limit_key\s+zone=api:10m\s+rate=10r/s;", conf)
    assert "limit_req_status 429;" in conf
    assert "limit_req zone=api burst=30 nodelay;" in conf
    admin_block = re.search(r"location ~ \^/\(admin\|docs\|openapi\\\.json\)[^{]*\{(.*?)\n        \}", conf, re.S)
    assert admin_block, "operator-only location block missing"
    assert "include /etc/nginx/certs/admin_allow.conf;" in admin_block.group(1)
    assert "deny all;" in admin_block.group(1)
    assert re.search(r"limit_except GET HEAD\s*\{[^}]*admin_allow\.conf;[^}]*deny all;", conf, re.S)
    # Contracts used by k6 must stay on their own, un-restricted paths.
    assert re.search(r"location = /api/v1/map/incidents\s*\{", conf)
    assert "proxy_cache_valid 200 5s;" in conf


def test_nginx_baseline_differs_from_production_conf_only_by_cache_lines():
    """T19-B: the cache-OFF baseline must carry the SAME security blocks, so a cache on/off comparison stays clean."""
    import difflib

    prod = (_LB / "nginx" / "nginx.conf").read_text(encoding="utf-8").splitlines()
    base = (_LB / "nginx" / "nginx.baseline.conf").read_text(encoding="utf-8").splitlines()
    changed = [
        line[2:]
        for line in difflib.unified_diff(prod, base, lineterm="", n=0)
        if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    security_markers = ("admin_allow", "limit_req", "rate_limit_exempt", "api_limit_key", "limit_except", "deny all")
    assert not [c for c in changed if any(m in c for m in security_markers)], changed
    cache_markers = ("proxy_cache", "keys_zone", "levels=", "max_size", "inactive=", "use_temp_path", "X-Cache-Status",
                     "Cache-OFF", "micro-cache", "Strict-Transport", "X-Content-Type", "X-Frame", "levels")
    assert all(any(m in c for m in cache_markers) or not c.strip() for c in changed), changed


def test_bootstrap_generates_allowlists_without_unrestricted_cidr():
    script = (_LB / "scripts" / "bootstrap-lb-mon.sh").read_text(encoding="utf-8")
    assert "admin_allow.conf" in script and "rate_limit_exempt.conf" in script
    assert "allow %s;" in script
    assert 'LOADTEST_CIDR" == "0.0.0.0/0"' in script
    assert "CIDR_RE=" in script  # rejects config-injection through the CIDR value
    example = (_LB / ".env.example").read_text(encoding="utf-8")
    assert "ADMIN_SSH_CIDR" in example and "LOADTEST_CIDR" in example
