"""T28B: public/admin split of the 3-axis assessment history (Step 3)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api import deps as api_deps
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import EventAssessment, Incident
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now

PW = "t28b-correct-horse"
GOOD = ("operator", PW)
REASON = "UNIQUE-REASON-t28b-official-feed-confirmed"
RULE = "R99_T28B_PROBE"


@pytest.fixture
def sqlite_factory():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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


def _seed_incident(factory) -> int:
    now = utc_now()
    with factory() as session:
        inc = Incident(
            representative_title="T28B probe incident",
            summary="probe",
            incident_type="military_action",
            region="서해5도",
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=5),
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(inc)
        session.flush()
        session.add(
            EventAssessment(
                incident_id=inc.id,
                rule_id=RULE,
                rule_version="v1",
                action=AssessmentAction.URGENT_ALERT,
                severity=SeverityLevel.HIGH,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                decision_reason=REASON,
                matched_conditions={"probe": True},
                assessed_at=now,
            )
        )
        session.commit()
        return inc.id


def _app(sqlite_factory, **overrides):
    engine, factory = sqlite_factory
    app = create_app(Settings(environment="testing", **overrides))
    app.state.engine = engine
    app.state.session_factory = factory
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.anyio
async def test_public_incident_html_and_api_have_no_assessment_history(sqlite_factory):
    app = _app(sqlite_factory, admin_password=PW)
    inc_id = _seed_incident(sqlite_factory[1])
    async with app.router.lifespan_context(app), _client(app) as client:
        html = await client.get(f"/incidents/{inc_id}")
        assert html.status_code == 200
        assert "T28B probe incident" in html.text
        for needle in ("3축 평가 이력", REASON, RULE, "Explainability"):
            assert needle not in html.text, needle

        api = await client.get(f"/api/v1/incidents/{inc_id}")
        assert api.status_code == 200
        assert "assessments" not in api.json()
        assert REASON not in api.text and RULE not in api.text


@pytest.mark.anyio
async def test_assessment_history_is_admin_only_api_and_html(sqlite_factory):
    app = _app(sqlite_factory, admin_password=PW)
    inc_id = _seed_incident(sqlite_factory[1])
    async with app.router.lifespan_context(app), _client(app) as client:
        for url in (f"/api/v1/incidents/{inc_id}/assessments", f"/admin/incidents/{inc_id}"):
            denied = await client.get(url)
            assert denied.status_code == 401, url
            assert REASON not in denied.text
            wrong = await client.get(url, auth=("operator", "nope"))
            assert wrong.status_code == 401, url

        ok_api = await client.get(f"/api/v1/incidents/{inc_id}/assessments", auth=GOOD)
        assert ok_api.status_code == 200
        body = ok_api.json()
        assert body["incident_id"] == inc_id
        assert body["assessments"][0]["rule_id"] == RULE
        assert body["assessments"][0]["decision_reason"] == REASON

        ok_html = await client.get(f"/admin/incidents/{inc_id}", auth=GOOD)
        assert ok_html.status_code == 200
        assert "3축 평가 이력" in ok_html.text
        assert REASON in ok_html.text

        missing = await client.get("/admin/incidents/999999", auth=GOOD)
        assert missing.status_code == 404



def _dashboard_src() -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / "src/war_alarm/web/templates/dashboard.html").read_text(
        encoding="utf-8"
    )


def test_unlocated_and_hybrid_panels_live_in_their_own_tabs():
    src = _dashboard_src()
    for tab in ("unlocated", "hybrid"):
        assert f'id="tab-{tab}"' in src and f'aria-controls="tabpanel-{tab}"' in src
        assert f'id="tabpanel-{tab}"' in src
    assert src.count('id="unlocated-events-panel"') == 1
    assert src.count('id="non-geo-domain-cards"') == 1
    feed = src.index('id="tabpanel-feed"')
    sensors = src.index('id="tabpanel-sensors"')
    unl = src.index('id="tabpanel-unlocated"')
    hyb = src.index('id="tabpanel-hybrid"')
    # the originals no longer sit at the bottom of the feed tab
    assert not (feed < src.index('id="unlocated-events-panel"') < sensors)
    assert not (feed < src.index('id="non-geo-domain-cards"') < sensors)
    assert unl < src.index('id="unlocated-events-panel"') < hyb < src.index('id="non-geo-domain-cards"')
    # tab choice is remembered like dashboard_filters.js (localStorage, errors swallowed)
    assert "waralarm.dashboard.tab.v1" in src
    assert 'id="tab-unlocated-count"' in src and 'id="tab-hybrid-count"' in src


@pytest.mark.anyio
async def test_admin_console_tabs_headers_and_auth_and_public_pages_stay_clean(sqlite_factory):
    app = _app(sqlite_factory, admin_password=PW)
    async with app.router.lifespan_context(app), _client(app) as client:
        assert (await client.get("/admin")).status_code == 401
        page = await client.get("/admin", auth=GOOD)
        assert page.status_code == 200
        assert page.headers.get("x-war-alarm-instance")
        for key in ("overview", "maperr", "success", "freshness", "ingest", "ai"):
            assert f'id="admin-tab-{key}"' in page.text and f'id="admin-panel-{key}"' in page.text
        assert 'id="ingest-failure-log"' in page.text and 'id="ai-status"' in page.text
        assert "인스턴스별 메모리" in page.text

        # public surfaces never carry ingest errors or AI status
        for url in ("/", "/about", "/api/v1/status"):
            r = await client.get(url)
            assert r.status_code == 200, url
            for needle in ("수집 장애 로그", "ingest-failure-log", "ai-status", "ai-state-badge", "ops:ingest", "ops:ai", "X-War-Alarm-Instance"):
                assert needle not in r.text, (url, needle)
            assert "x-war-alarm-instance" not in {k.lower() for k in r.headers}
