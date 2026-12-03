"""Comprehensive socket-free ASGI integration tests for FastAPI status, incidents, and dashboard (T07)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine, delete, insert, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.api.deps import get_readonly_db_session
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
    SourceState,
)
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now


@pytest.fixture
def in_memory_engine():
    """In-memory SQLite engine with foreign keys enabled and BigInteger variant."""
    modified_cols = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        # Restore original column types so other test files with their own mutations run cleanly
        for col, orig in modified_cols:
            col.type = orig


@pytest.fixture
def session_factory(in_memory_engine):
    """Session factory for SQLite in-memory test database."""
    return sessionmaker(
        bind=in_memory_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


@pytest.fixture
def test_app(in_memory_engine, session_factory):
    """FastAPI app instance configured for testing."""
    test_settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
    )
    app = create_app(test_settings)
    app.state.engine = in_memory_engine
    app.state.session_factory = session_factory
    return app


@pytest.fixture
async def client(test_app):
    """Provide an ASGI in-memory client running inside FastAPI lifespan_context."""
    async with test_app.router.lifespan_context(test_app):
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac


@pytest.mark.anyio
async def test_healthz_and_readyz_probes(client, session_factory):
    """Verify lightweight /healthz and database-pinging /readyz."""
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "alive"

    resp_ready = await client.get("/readyz")
    assert resp_ready.status_code == 200
    assert resp_ready.json()["status"] == "ready"
    assert resp_ready.json()["database"] == "connected"


@pytest.mark.anyio
async def test_readyz_database_unavailable_returns_503(test_app):
    """Verify /readyz returns RFC 7807 503 on database connectivity failure."""
    def broken_session():
        mock_sess = MagicMock()
        mock_sess.execute.side_effect = RuntimeError("Simulated connection timeout")
        yield mock_sess

    test_app.dependency_overrides[get_readonly_db_session] = broken_session
    try:
        async with test_app.router.lifespan_context(test_app):
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                resp = await ac.get("/readyz")
                assert resp.status_code == 503
                data = resp.json()
                assert data["code"] == "DATABASE_UNAVAILABLE"
                assert data["status"] == 503
    finally:
        test_app.dependency_overrides.clear()


@pytest.mark.anyio
async def test_system_status_three_tier_evaluation(client, session_factory):
    """Verify 3-tier status evaluation ('healthy', 'degraded', 'unhealthy') against SLA metrics."""
    now = utc_now()

    # 1. Healthy baseline
    with session_factory() as session:
        src = Source(
            id="src_healthy",
            name="Healthy Feed",
            url="https://example.com/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            created_at=now,
        )
        st = SourceState(
            source_id="src_healthy",
            last_success_at=now - timedelta(seconds=60),
            consecutive_failures=0,
            health_status=SourceHealthStatus.HEALTHY,
        )
        session.add_all([src, st])
        session.commit()

    resp = await client.get("/api/v1/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["collectors"]["healthy_sources"] == 1
    assert data["alert_pipeline"]["dead_letter_count"] == 0

    # 2. Degraded state: introduce a dead_letter alert
    with session_factory() as session:
        inc = Incident(
            representative_title="Test Incident",
            incident_type="crisis",
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.UNVERIFIED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(inc)
        session.flush()

        dead_alert = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="dead_key_1",
            status=AlertOutboxStatus.DEAD_LETTER,
            attempt_count=5,
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(dead_alert)
        session.commit()

    resp_degraded = await client.get("/api/v1/status")
    assert resp_degraded.status_code == 200
    assert resp_degraded.json()["status"] == "degraded"
    assert resp_degraded.json()["alert_pipeline"]["dead_letter_count"] == 1


@pytest.mark.anyio
async def test_incident_list_filtering_and_keyset_cursor_pagination(client, session_factory):
    """Verify deterministic keyset cursor pagination and multi-axis filtering."""
    base_time = utc_now()

    # Seed 25 incidents with distinct observed_at
    with session_factory() as session:
        incidents = []
        for i in range(25):
            obs_time = base_time - timedelta(minutes=i * 10)
            sev = SeverityLevel.HIGH if i % 2 == 0 else SeverityLevel.CAUTION
            inc = Incident(
                representative_title=f"Incident #{i} Title",
                incident_type="security",
                region="서해5도" if i < 15 else "동해안",
                severity=sev,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED if i % 3 == 0 else VerificationStatus.UNVERIFIED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=obs_time,
                last_observed_at=obs_time,
                created_at=obs_time,
                updated_at=obs_time,
            )
            incidents.append(inc)
        session.add_all(incidents)
        session.commit()

    # Page 1: limit 10
    resp1 = await client.get("/api/v1/incidents?limit=10")
    assert resp1.status_code == 200
    page1 = resp1.json()
    assert len(page1["items"]) == 10
    assert page1["has_more"] is True
    cursor1 = page1["next_cursor"]
    assert cursor1 is not None

    # Page 2: with cursor
    resp2 = await client.get(f"/api/v1/incidents?limit=10&cursor={cursor1}")
    assert resp2.status_code == 200
    page2 = resp2.json()
    assert len(page2["items"]) == 10
    assert page2["has_more"] is True
    cursor2 = page2["next_cursor"]

    # Verify deterministic ordering: page1 IDs and page2 IDs must have zero overlap
    p1_ids = {item["id"] for item in page1["items"]}
    p2_ids = {item["id"] for item in page2["items"]}
    assert p1_ids.isdisjoint(p2_ids)

    # Page 3: last 5 items
    resp3 = await client.get(f"/api/v1/incidents?limit=10&cursor={cursor2}")
    assert resp3.status_code == 200
    page3 = resp3.json()
    assert len(page3["items"]) == 5
    assert page3["has_more"] is False
    assert page3["next_cursor"] is None

    # Filtering by severity & region
    resp_filter = await client.get("/api/v1/incidents?severity=high&region=서해5도")
    assert resp_filter.status_code == 200
    filter_data = resp_filter.json()
    for item in filter_data["items"]:
        assert item["severity"] == "high"
        assert item["region"] == "서해5도"

    # Malformed cursor returns 400 Bad Request (RFC 7807)
    resp_bad = await client.get("/api/v1/incidents?cursor=not-a-valid-cursor")
    assert resp_bad.status_code == 400
    assert resp_bad.json()["code"] == "INVALID_CURSOR"


@pytest.mark.anyio
async def test_incident_detail_provenance_and_explainability(client, session_factory):
    """Verify N+1-free incident details with provenance timeline and 3-axis assessments."""
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="jcs_rss",
            name="Joint Chiefs of Staff",
            url="https://jcs.mil.kr/rss",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.OFFICIAL,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)

        rec = SourceRecord(
            source_id="jcs_rss",
            external_id="JCS-001",
            url="https://jcs.mil.kr/news/1",
            title="North Coast Artillery Drill Alert",
            body_or_summary="Artillery drills detected near Northern Limit Line",
            published_at=now - timedelta(minutes=10),
            observed_at=now - timedelta(minutes=5),
            dedupe_key="dedupe_jcs_001",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(rec)
        session.flush()

        inc = Incident(
            representative_title="NLL Coastal Artillery Activity Detected",
            summary="Official military report confirms multiple coastal artillery shots.",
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

        link = IncidentSource(
            incident_id=inc.id,
            source_record_id=rec.id,
            link_reason="official_title_semantic_match_0.92",
            linked_at=now,
        )
        session.add(link)

        assessment = EventAssessment(
            incident_id=inc.id,
            rule_id="R03_OFFICIAL_CRISIS",
            rule_version="v1.0.0",
            action=AssessmentAction.URGENT_ALERT,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            decision_reason="Official JCS feed confirmed coastal firing near NLL.",
            matched_conditions={"official_sources": 1, "keywords": ["artillery", "NLL"]},
            assessed_at=now,
        )
        session.add(assessment)
        session.commit()
        inc_id = inc.id

    resp = await client.get(f"/api/v1/incidents/{inc_id}")
    assert resp.status_code == 200
    detail = resp.json()

    assert detail["id"] == inc_id
    assert detail["representative_title"] == "NLL Coastal Artillery Activity Detected"
    assert detail["severity"] == "high"
    assert detail["verification_status"] == "official_confirmed"

    # Provenance
    assert len(detail["provenance"]) == 1
    prov = detail["provenance"][0]
    assert prov["source_id"] == "jcs_rss"
    assert prov["source_name"] == "Joint Chiefs of Staff"
    assert prov["is_official"] is True
    assert prov["link_reason"] == "official_title_semantic_match_0.92"

    # Assessments are operator-only since T28B: the public payload must not carry them.
    assert "assessments" not in detail
    resp_asm = await client.get(f"/api/v1/incidents/{inc_id}/assessments")
    assert resp_asm.status_code == 200  # testing env without admin_password leaves operator routes open
    asm = resp_asm.json()["assessments"][0]
    assert len(resp_asm.json()["assessments"]) == 1
    assert asm["rule_id"] == "R03_OFFICIAL_CRISIS"
    assert asm["action"] == "urgent_alert"
    assert asm["decision_reason"] == "Official JCS feed confirmed coastal firing near NLL."

    # Non-existent incident returns 404
    resp_404 = await client.get("/api/v1/incidents/999999")
    assert resp_404.status_code == 404
    assert resp_404.json()["code"] == "INCIDENT_NOT_FOUND"


@pytest.mark.anyio
async def test_sources_and_alerts_endpoints(client, session_factory):
    """Verify /api/v1/sources and /api/v1/alerts endpoints."""
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="src_telemetry_1",
            name="News Feed 1",
            url="https://news.example.com/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            created_at=now,
        )
        st = SourceState(
            source_id="src_telemetry_1",
            last_success_at=now - timedelta(seconds=120),
            consecutive_failures=0,
            health_status=SourceHealthStatus.HEALTHY,
        )
        session.add_all([src, st])

        inc = Incident(
            representative_title="Alert Parent",
            incident_type="crisis",
            severity=SeverityLevel.INFO,
            verification_status=VerificationStatus.UNVERIFIED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(inc)
        session.flush()

        outbox_item = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="alert_key_xyz",
            status=AlertOutboxStatus.SENT,
            sent_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(outbox_item)
        session.flush()

        delivery = AlertDelivery(
            outbox_id=outbox_item.id,
            channel="telegram",
            attempted_at=now,
            result=AlertDeliveryResult.SUCCESS,
            external_message_id="msg_9988",
            http_status=200,
            duration_ms=45,
        )
        session.add(delivery)
        session.commit()

    # /api/v1/sources
    resp_sources = await client.get("/api/v1/sources")
    assert resp_sources.status_code == 200
    src_data = resp_sources.json()["sources"]
    assert any(s["id"] == "src_telemetry_1" for s in src_data)

    # /api/v1/alerts/status
    resp_alerts = await client.get("/api/v1/alerts/status")
    assert resp_alerts.status_code == 200
    alerts_data = resp_alerts.json()
    assert alerts_data["queue_status"]["sent"] >= 1

    # /api/v1/alerts/outbox
    resp_outbox = await client.get("/api/v1/alerts/outbox")
    assert resp_outbox.status_code == 200
    assert len(resp_outbox.json()) >= 1

    # /api/v1/alerts/deliveries
    resp_deliveries = await client.get("/api/v1/alerts/deliveries")
    assert resp_deliveries.status_code == 200
    deliv_data = resp_deliveries.json()
    assert len(deliv_data) >= 1
    assert deliv_data[0]["result"] == "success"


@pytest.mark.anyio
async def test_readonly_session_enforcement(session_factory):
    """Verify that get_readonly_db_session strictly blocks ORM flushes, Core DML (INSERT/UPDATE/DELETE), and raw write SQL."""
    mock_request = MagicMock()
    mock_request.app.state.session_factory = session_factory

    session_gen = get_readonly_db_session(mock_request)
    session = next(session_gen)
    try:
        # 1. ORM flush guard
        new_src = Source(
            id="illegal_src_orm",
            name="Illegal Write Attempt ORM",
            url="https://bad.example.com",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
        )
        session.add(new_src)
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.flush()

        session.expunge(new_src)

        # 2. Core DML insert guard
        core_insert = insert(Source).values(
            id="illegal_src_core",
            name="Illegal Write Attempt Core",
            url="https://bad.example.com",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(core_insert)

        # 3. Core DML update guard
        core_update = update(Source).where(Source.id == "illegal_src_core").values(name="Updated")
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(core_update)

        # 4. Core DML delete guard
        core_delete = delete(Source).where(Source.id == "illegal_src_core")
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(core_delete)

        # 5. Raw SQL DML insert guard
        raw_insert = text(
            "INSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled) "
            "VALUES ('illegal_src_raw', 'raw', 'http://a', 'rss', 'rss_atom', 300, 1)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(raw_insert)

        # 6. Raw SQL DML update guard
        raw_update = text("UPDATE sources SET name = 'hacked' WHERE id = 'illegal_src_raw'")
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(raw_update)

        # 7. Raw SQL DML delete guard
        raw_delete = text("DELETE FROM sources WHERE id = 'illegal_src_raw'")
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(raw_delete)

        # 8. Comment-prefixed raw SQL DML guard (block & line comments)
        comment_block_sql = text(
            "/* dangerous write attempt */ INSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled) "
            "VALUES ('illegal_comment_block', 'cb', 'http://cb', 'rss', 'rss_atom', 300, 1)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(comment_block_sql)

        comment_line_sql = text(
            "-- inline comment\nINSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled) "
            "VALUES ('illegal_comment_line', 'cl', 'http://cl', 'rss', 'rss_atom', 300, 1)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(comment_line_sql)

        # 9. CTE-prefixed raw SQL DML guards (WITH ... INSERT/UPDATE/DELETE)
        cte_insert_sql = text(
            "WITH cte AS (SELECT 'illegal_cte' AS id) "
            "INSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled) "
            "VALUES ('illegal_cte', 'cte', 'http://cte', 'rss', 'rss_atom', 300, 1)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(cte_insert_sql)

        cte_update_sql = text(
            "WITH cte AS (SELECT 'illegal_src_raw' AS id) "
            "UPDATE sources SET name = 'mutated_by_cte' WHERE id IN (SELECT id FROM cte)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(cte_update_sql)

        cte_delete_sql = text(
            "WITH cte AS (SELECT 'illegal_src_raw' AS id) "
            "DELETE FROM sources WHERE id IN (SELECT id FROM cte)"
        )
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(cte_delete_sql)

        # 10. Legitimate read-only CTE and string literal with DML keyword must NOT be blocked
        read_cte_sql = text("WITH cte AS (SELECT 42 AS num) SELECT num FROM cte")
        val = session.execute(read_cte_sql).scalar()
        assert val == 42

        literal_dml_sql = text("SELECT 'INSERT INTO dummy' AS phrase")
        phrase = session.execute(literal_dml_sql).scalar()
        assert phrase == "INSERT INTO dummy"
    finally:
        try:
            next(session_gen)
        except StopIteration:
            pass


@pytest.mark.postgres
def test_pg_readonly_session_set_transaction_read_only_blocks_dml(pg_engine):
    """Verify that on real PostgreSQL, get_readonly_db_session enforces DB-level SET TRANSACTION READ ONLY,

    inherits engine-wide statement_timeout on normal sessions, and cancels queries exceeding the timeout.
    """
    pg_session_factory = sessionmaker(
        bind=pg_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    # 1. Seed a record using a normal write session
    with pg_session_factory() as write_sess:
        write_sess.execute(text("DELETE FROM sources WHERE id = 'pg_ro_seed'"))
        write_sess.execute(
            text(
                "INSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled, is_official, created_at, updated_at) "
                "VALUES ('pg_ro_seed', 'Initial Seed', 'https://example.com/seed', 'rss', 'rss_atom', 300, true, false, NOW(), NOW())"
            )
        )
        write_sess.commit()

    mock_request = MagicMock()
    mock_request.app.state.session_factory = pg_session_factory

    session_gen = get_readonly_db_session(mock_request)
    session = next(session_gen)
    try:
        # A. Verify engine-level statement_timeout is active on normal request sessions
        st_timeout = session.execute(text("SHOW statement_timeout")).scalar()
        assert st_timeout in ("5s", "5000ms")

        # B. In-memory listener guard verification on PostgreSQL
        core_upd = update(Source).where(Source.id == "pg_ro_seed").values(name="Hacked Via Core")
        with pytest.raises(RuntimeError, match="strictly prohibited in read-only sessions"):
            session.execute(core_upd)

        # C. Temporarily bypass in-memory guards to directly verify PostgreSQL engine-level SET TRANSACTION READ ONLY
        from sqlalchemy import event
        from war_alarm.api.deps import _prevent_write_execution_in_readonly
        try:
            event.remove(session, "do_orm_execute", _prevent_write_execution_in_readonly)
        except Exception:
            pass

        # PostgreSQL engine must reject INSERT under SET TRANSACTION READ ONLY
        raw_insert = text(
            "INSERT INTO sources (id, name, url, source_type, parser_type, poll_interval_seconds, is_enabled, is_official, created_at, updated_at) "
            "VALUES ('pg_ro_test', 'Postgres RO Test', 'https://example.com/feed', 'rss', 'rss_atom', 300, true, false, NOW(), NOW())"
        )
        with pytest.raises(Exception, match="(?i)read-only transaction"):
            session.execute(raw_insert)

        # Roll back the aborted transaction and re-engage read-only transaction for UPDATE test
        session.rollback()
        session.execute(text("SET TRANSACTION READ ONLY"))

        # PostgreSQL engine must also reject UPDATE under SET TRANSACTION READ ONLY
        raw_update = text("UPDATE sources SET name = 'Mutated Under RO' WHERE id = 'pg_ro_seed'")
        with pytest.raises(Exception, match="(?i)read-only transaction"):
            session.execute(raw_update)
    finally:
        try:
            next(session_gen)
        except StopIteration:
            pass

    # 2. Verify query cancellation on exceeding statement_timeout via create_db_engine
    from war_alarm.db.session import create_db_engine
    real_pg_url = pg_engine.url.render_as_string(hide_password=False)
    short_timeout_settings = Settings(
        environment="testing",
        db_statement_timeout_sec=1,
        database_url="sqlite:///main.db",
        test_database_url=real_pg_url,
    )
    short_engine = create_db_engine(short_timeout_settings, database_url=real_pg_url)
    try:
        with short_engine.connect() as short_conn:
            timeout_str = short_conn.execute(text("SHOW statement_timeout")).scalar()
            assert timeout_str in ("1s", "1000ms")
            with pytest.raises(Exception, match="(?i)(canceling statement due to statement timeout|query canceled)"):
                short_conn.execute(text("SELECT pg_sleep(1.5)"))
    finally:
        short_engine.dispose()


@pytest.mark.anyio
async def test_secret_redaction_and_db_exception_protection(test_app, caplog):
    """Verify that credentials, passwords, usernames, hosts, SQL parameters, and tokens are never leaked in API responses or logs across all routes."""
    import logging
    caplog.set_level(logging.DEBUG)

    fake_secret_password = "super_classified_db_pass_12345"
    fake_user = "war_operator_secret"
    fake_host = "10.99.88.77"
    fake_token = "bot123456789:ABCdefGHIjklMNOpqrsTUVwxyz1234567"
    fake_discord = "https://discord.com/api/webhooks/987654321/secret_discord_token_xyz"
    fake_slack = "https://hooks.slack.com/services/T01234/B56789/secret_slack_token_abc"
    fake_sql_param = "secret_sql_param_value_never_leak"

    def leaking_session():
        from sqlalchemy.exc import OperationalError
        mock_sess = MagicMock()
        err = OperationalError(
            f"FATAL: password authentication failed for user '{fake_user}' at postgresql://{fake_user}:{fake_secret_password}@{fake_host}:5432/war_alarm with token {fake_token} and webhook {fake_discord} {fake_slack} [parameters: ('{fake_sql_param}',)]",
            params=(fake_sql_param,),
            orig=Exception("driver auth failure"),
        )
        mock_sess.scalars.side_effect = err
        mock_sess.execute.side_effect = err
        yield mock_sess

    test_app.dependency_overrides[get_readonly_db_session] = leaking_session
    try:
        async with test_app.router.lifespan_context(test_app):
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                # 1. Incident list endpoint (503 database unavailable)
                resp_inc = await ac.get("/api/v1/incidents")
                assert resp_inc.status_code == 503

                # 2. Readyz probe (503 database unavailable)
                resp_ready = await ac.get("/readyz")
                assert resp_ready.status_code == 503

                # 3. Status telemetry endpoint (503 database unavailable)
                resp_stat = await ac.get("/api/v1/status")
                assert resp_stat.status_code == 503

                # 4. RequestValidationError (422) query param input must never reflect raw secrets/tokens in response
                bad_query_param = f"postgresql://{fake_user}:{fake_secret_password}@{fake_host}:5432/war_alarm"
                resp_val = await ac.get(f"/api/v1/incidents?limit={bad_query_param}")
                assert resp_val.status_code == 422
                val_body = resp_val.text
                assert fake_secret_password not in val_body
                assert fake_user not in val_body
                assert fake_host not in val_body
                assert "query.limit" in val_body

                all_bodies = resp_inc.text + resp_ready.text + resp_stat.text + val_body
                server_logs = "\n".join(rec.getMessage() for rec in caplog.records if not rec.name.startswith("httpx"))

                # Strict assertion across responses and server logs: ZERO raw sensitive secrets
                for secret in (
                    fake_secret_password,
                    fake_user,
                    fake_host,
                    fake_token,
                    fake_discord,
                    fake_slack,
                    fake_sql_param,
                ):
                    assert secret not in all_bodies, f"Secret {secret!r} leaked in API response!"
                    assert secret not in server_logs, f"Secret {secret!r} leaked in server logs!"
    finally:
        test_app.dependency_overrides.clear()


@pytest.mark.anyio
async def test_dashboard_ssr_rendering(client, session_factory):
    """Verify Jinja2 SSR rendering for Situation Room dashboard and incident details."""
    now = utc_now()
    with session_factory() as session:
        inc = Incident(
            representative_title="SSR Crisis Incident Header",
            summary="Sample summary for HTML rendering check.",
            incident_type="crisis_air",
            region="서울/수도권",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(inc)
        session.commit()
        inc_id = inc.id

    # 1. Main Dashboard
    resp = await client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    html = resp.text
    assert "WAR-ALARM" in html and 'class="wordmark-text"' in html  # T20 Step 4 wordmark header
    assert "실시간 위기 사건" in html and "(Live Incidents)" not in html
    assert "SSR Crisis Incident Header" in html
    assert "CRITICAL" in html
    assert "다중출처" in html

    # 2. Incident Detail View
    resp_detail = await client.get(f"/incidents/{inc_id}")
    assert resp_detail.status_code == 200
    detail_html = resp_detail.text
    assert "사건 상세" in detail_html
    assert "SSR Crisis Incident Header" in detail_html
    assert "Sample summary for HTML rendering check." in detail_html
    assert "수합된 원본 출처 증거" in detail_html

    # 3. Missing Incident in HTML returns 404
    resp_missing = await client.get("/incidents/999999")
    assert resp_missing.status_code == 404


@pytest.mark.anyio
async def test_lifespan_startup_and_shutdown_in_threadpool(test_app):
    """Verify that lifespan startup ping, timeout defense, and shutdown dispose complete cleanly without lingering connections."""
    disposed = False
    original_dispose = test_app.state.engine.dispose

    def tracking_dispose():
        nonlocal disposed
        disposed = True
        original_dispose()

    test_app.state.engine.dispose = tracking_dispose

    async with test_app.router.lifespan_context(test_app):
        # Startup ping was already executed
        assert test_app.state.session_factory is not None

    # After exit, dispose must have been called
    assert disposed is True

    # Test startup failure / timeout simulation: engine dispose must be triggered and unhandled DSN masked
    failing_engine = MagicMock()
    failing_engine.connect.side_effect = RuntimeError("FATAL: connection to postgresql://user:my_secret_pw@1.2.3.4:5432/db timed out")
    test_app.state.engine = failing_engine

    with pytest.raises(RuntimeError) as exc_info:
        async with test_app.router.lifespan_context(test_app):
            pass

    # Error message must be sanitized
    assert "my_secret_pw" not in str(exc_info.value)
    assert "***REDACTED" in str(exc_info.value)
    # Dispose must have been called on failure
    assert failing_engine.dispose.called

    # Test startup timeout simulation: engine dispose must be triggered and clean RuntimeError raised without leaking
    timeout_engine = MagicMock()
    timeout_engine.connect.side_effect = TimeoutError("Connection attempt timed out past deadline")
    test_app.state.engine = timeout_engine

    with pytest.raises(RuntimeError) as exc_info_timeout:
        async with test_app.router.lifespan_context(test_app):
            pass

    assert "Database initialization failed during lifespan startup" in str(exc_info_timeout.value)
    assert timeout_engine.dispose.called

    # 3. Timeout cancellation & detached worker thread behavior verification:
    # Verify that when an outer timeout cancels the lifespan ping coroutine:
    # a) The coroutine raises TimeoutError/RuntimeError immediately without waiting indefinitely.
    # b) The underlying thread running in asyncio.to_thread was NOT killed (as Python threads cannot be preempted)
    #    and completes asynchronously in the background.
    # c) engine.dispose() was executed upon timeout so the connection pool is retired.
    import threading
    import time

    thread_started = threading.Event()
    thread_finished = threading.Event()

    def delayed_connect():
        thread_started.set()
        time.sleep(0.08)
        thread_finished.set()
        raise RuntimeError("Socket connect failure after sleep")

    delayed_engine = MagicMock()
    delayed_engine.connect.side_effect = delayed_connect
    test_app.state.engine = delayed_engine

    with pytest.raises((TimeoutError, RuntimeError)):
        async with asyncio.timeout(0.02):
            async with test_app.router.lifespan_context(test_app):
                pass

    assert thread_started.is_set(), "Worker thread should have started"
    thread_finished.wait(timeout=1.0)
    assert thread_finished.is_set(), "Worker thread should run to completion detached in background"
    assert delayed_engine.dispose.called, "engine.dispose() must be called to retire the pool"


@pytest.mark.anyio
async def test_bad_request_enum_filters_return_rfc7807(client):
    """Verify that invalid enum query filters return RFC 7807 400 Bad Request."""
    resp = await client.get("/api/v1/incidents?severity=super_critical")
    assert resp.status_code == 400
    problem = resp.json()
    assert problem["status"] == 400
    assert problem["code"] == "INVALID_ENUM_VALUE"
    assert "super_critical" in problem["detail"]


@pytest.mark.anyio
async def test_risk_indicator_board_summarizes_domains_and_region_percentages(client, session_factory):
    """Verify Risk Indicator Summary Board aggregates risk domains and per-location percentages on GET /."""
    from war_alarm.web.router import build_risk_board_summary

    now = utc_now()
    sample_incidents = [
        ("동해 탄도미사일 발사 포착", "북한이 동해상으로 탄도미사일을 발사했다.", "missile", "동해", SeverityLevel.CRITICAL, VerificationStatus.OFFICIAL_CONFIRMED),
        ("평양 발 해킹 그룹 가상자산 탈취", "라자루스 연계 해킹 조직의 가상자산 탈취 정황이 보고됐다.", "general_alert", "평양", SeverityLevel.HIGH, VerificationStatus.MULTI_SOURCE_CONFIRMED),
        ("대북 금융제재 및 자산동결 발표", "금융 당국이 추가 대북 제재와 자산 동결 조치를 발표했다.", "general_alert", "서울/수도권", SeverityLevel.CAUTION, VerificationStatus.OFFICIAL_CONFIRMED),
        ("동해상 선박 이동 통제", "동해 일대 접경 해역 경계 조치가 발령됐다.", "border_clash", "동해", SeverityLevel.HIGH, VerificationStatus.SINGLE_SOURCE),
    ]

    with session_factory() as session:
        for idx, (title, summary, inc_type, region, sev, ver) in enumerate(sample_incidents):
            ts = now - timedelta(minutes=idx * 5)
            session.add(
                Incident(
                    representative_title=title,
                    summary=summary,
                    incident_type=inc_type,
                    region=region,
                    severity=sev,
                    verification_status=ver,
                    status=IncidentStatus.ACTIVE,
                    first_observed_at=ts,
                    last_observed_at=ts,
                    event_time=ts,
                    created_at=ts,
                    updated_at=ts,
                )
            )
        session.commit()

    unit_summary = build_risk_board_summary(
        [
            {
                "representative_title": t,
                "summary": s,
                "incident_type": it,
                "region": reg,
                "severity": sev,
                "verification_status": ver,
            }
            for t, s, it, reg, sev, ver in sample_incidents
        ]
    )
    assert unit_summary["total_count"] == 4
    assert unit_summary["sample_limit"] == 30
    assert unit_summary["alert_grade_pct"] == 100.0
    assert unit_summary["verified_count"] == 3
    assert unit_summary["verified_pct"] == 75.0

    domain_by_key = {d["key"]: d for d in unit_summary["domains"]}
    assert domain_by_key["war_military"]["count"] == 2
    assert domain_by_key["war_military"]["pct"] == 50.0
    assert domain_by_key["cyber_hacking"]["count"] == 1
    assert domain_by_key["cyber_hacking"]["pct"] == 25.0
    assert domain_by_key["financial_sanctions"]["count"] == 1
    assert domain_by_key["financial_sanctions"]["pct"] == 25.0

    region_by_name = {r["region"]: r for r in unit_summary["regions"]}
    assert region_by_name["동해"]["count"] == 2
    assert region_by_name["동해"]["pct"] == 50.0
    assert region_by_name["평양"]["count"] == 1
    assert region_by_name["평양"]["pct"] == 25.0
    assert region_by_name["서울/수도권"]["count"] == 1
    assert region_by_name["서울/수도권"]["pct"] == 25.0

    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert 'id="risk-indicator-board"' in html
    assert "관측 사건 기반 통계 지표 (발발 확률 예측 아님)" in html
    assert "최근 활성·갱신 사건 최대 30건 표본 기준" in html
    assert "전체 7일 누적 집계 아님" in html
    assert "전쟁·군사 위협" in html
    assert "사이버·해킹·전자전" in html
    assert "금융·제재·경제안보" in html
    assert "2건 (50.0%)" in html
    assert "1건 (25.0%)" in html
    assert "동해" in html
    assert "평양" in html
    assert "서울/수도권" in html


@pytest.mark.anyio
async def test_risk_domain_classification_python_and_js_rules_consistency(client):
    """Dashboard JS classifyRiskDomainJs must share the single RISK_DOMAIN_RULES payload from Python."""
    import json
    import re
    from war_alarm.web.router import RISK_DOMAIN_RULES, classify_risk_domain

    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    m = re.search(r"const RISK_DOMAIN_RULES = (\{.*?\});", html)
    assert m is not None, "RISK_DOMAIN_RULES JSON payload not found in dashboard HTML"
    injected_rules = json.loads(m.group(1))
    assert injected_rules == RISK_DOMAIN_RULES

    # Guard against divergence: JS must consume RISK_DOMAIN_RULES rather than inline duplicate keyword lists
    assert "rules.cyber_keywords" in html
    assert "rules.financial_keywords" in html
    assert "rules.civil_keywords" in html
    assert "rules.war_incident_types" in html
    assert "rules.war_keywords" in html

    cases = [
        ("border_clash", "서해 NLL 인근 GPS 교란 신호 탐지", "", "사이버·해킹·전자전"),
        ("general_alert", "라자루스 해킹 조직 가상자산 탈취", "", "사이버·해킹·전자전"),
        ("general_alert", "대북 금융제재 및 자산 동결 조치", "", "금융·제재·경제안보"),
        ("general_alert", "바이낸스 관련 제재 위반 조사", "", "금융·제재·경제안보"),
        ("evacuation", "연평도 주민 대피령 발령", "", "민방위·주민대피"),
        ("missile", "동해 탄도미사일 발사 포착", "", "전쟁·군사 위협"),
        ("military_talks", "남북 장성급 군사회담 개최", "", "외교·군사회담·기타 안보"),
    ]
    for inc_type, title, summary, expected_label in cases:
        assert classify_risk_domain(inc_type, title, summary)["label"] == expected_label


@pytest.mark.anyio
async def test_dashboard_incident_filter_bar_cursor_pagination_and_map_focus(client, session_factory):
    """Task S-02: Verify SSR filter bar, cursor pagination controls (more rows than one page), and map focus buttons."""
    import re

    from war_alarm.web.router import DASHBOARD_FEED_PAGE_SIZE

    now = utc_now()
    with session_factory() as session:
        for i in range(35):
            ts = now - timedelta(minutes=i * 5)
            session.add(
                Incident(
                    representative_title=f"Paginated Crisis #{i:02d}",
                    summary=f"Summary for crisis #{i:02d}",
                    incident_type="missile" if i % 2 == 0 else "general_alert",
                    region=None if i == 0 else "동해",
                    severity=SeverityLevel.HIGH if i % 2 == 0 else SeverityLevel.CAUTION,
                    verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                    status=IncidentStatus.ACTIVE,
                    first_observed_at=ts,
                    last_observed_at=ts,
                    event_time=ts,
                    created_at=ts,
                    updated_at=ts,
                )
            )
        session.commit()

    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Filter bar controls
    assert 'id="incident-filter-bar"' in html
    assert 'id="filter-severity"' in html
    assert 'id="filter-verification"' in html
    assert 'id="filter-window"' in html
    assert '<option value="24">최근 24시간</option>' in html
    assert '<option value="72">최근 72시간</option>' in html
    assert '<option value="168">최근 7일</option>' in html
    assert 'id="unlocated-events-toggle-btn"' in html
    assert 'id="unlocated-map-overlay-toggle-btn"' not in html
    assert "computeUnlocatedStagingCoords" not in html
    assert html.index('id="user-scope-control-bar"') < html.index('id="situation-map"') < html.index('id="risk-indicator-board"')
    assert 'id="filter-region"' in html
    assert 'id="incident-filter-apply"' in html
    assert 'id="incident-filter-reset"' in html
    assert 'id="incident-feed-list"' in html
    assert 'id="incident-feed-counter"' in html
    assert f"사건 {DASHBOARD_FEED_PAGE_SIZE}건" in html  # T19 Step 7 short first page; T20 Step 3 also reports the grouped card count

    # Map focus buttons appear for located incidents (e.g. 동해)
    assert 'class="incident-map-focus-btn"' in html
    assert 'data-region="동해"' in html

    # Pagination button is visible (not hidden) with non-empty data-next-cursor
    m_btn = re.search(r'<button[^>]*id="incident-load-more-btn"[^>]*>', html, re.S)
    assert m_btn is not None
    btn_tag = m_btn.group(0)
    assert "hidden" not in btn_tag
    m_cursor = re.search(r'data-next-cursor="([^"]+)"', btn_tag)
    assert m_cursor is not None and m_cursor.group(1), f"Expected non-empty cursor in {btn_tag}"

    # Verify extracted cursor works against GET /api/v1/incidents to load the remaining rows
    page2_resp = await client.get(f"/api/v1/incidents?limit=30&cursor={m_cursor.group(1)}")
    assert page2_resp.status_code == 200
    page2 = page2_resp.json()
    assert len(page2["items"]) == 35 - DASHBOARD_FEED_PAGE_SIZE
    assert page2["has_more"] is False


@pytest.mark.anyio
async def test_incident_detail_renders_geo_meta_and_sanitizes_provenance_url(client, session_factory):
    """Task S-03: Incident detail page must render map eligibility, exclusion reason, precision, and safe URLs."""
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="s03_src",
            name="S-03 Official Feed",
            url="https://example.org/rss",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.OFFICIAL,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)

        rec_bad_url = SourceRecord(
            source_id="s03_src",
            external_id="S03-BAD-URL",
            url="javascript:alert(1)",
            title="오산 공군기지 경계 강화",
            body_or_summary="오산 공군기지 일대 경계 태세 점검",
            published_at=now - timedelta(minutes=15),
            observed_at=now - timedelta(minutes=10),
            dedupe_key="dedupe_s03_bad_url",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        rec_good_url = SourceRecord(
            source_id="s03_src",
            external_id="S03-GOOD-URL",
            url="https://example.org/briefing/1",
            title="판문점 남북 군사회담 개최",
            body_or_summary="판문점에서 남북 장성급 군사회담이 열렸다.",
            published_at=now - timedelta(minutes=20),
            observed_at=now - timedelta(minutes=15),
            dedupe_key="dedupe_s03_good_url",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add_all([rec_bad_url, rec_good_url])
        session.flush()

        inc_eligible = Incident(
            representative_title="오산 공군기지 경계 태세 발령",
            summary="오산 공군기지 관련 경계 발표",
            incident_type="force_protection",
            region="오산 공군기지",
            report_kind="event",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=10),
            last_observed_at=now - timedelta(minutes=5),
            event_time=now - timedelta(minutes=10),
            created_at=now,
            updated_at=now,
        )
        inc_excluded = Incident(
            representative_title="판문점 남북 군사회담 개최",
            summary="판문점 군사회담 개최 안내",
            incident_type="military_talks",
            region="판문점",
            report_kind="event",
            map_eligible=False,
            map_exclusion_reason="non_security_type",
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=15),
            last_observed_at=now - timedelta(minutes=10),
            event_time=now - timedelta(minutes=15),
            created_at=now,
            updated_at=now,
        )
        session.add_all([inc_eligible, inc_excluded])
        session.flush()

        session.add_all([
            IncidentSource(
                incident_id=inc_eligible.id,
                source_record_id=rec_bad_url.id,
                link_reason="initial_official_report",
                linked_at=now,
            ),
            IncidentSource(
                incident_id=inc_excluded.id,
                source_record_id=rec_good_url.id,
                link_reason="initial_official_report",
                linked_at=now,
            ),
        ])
        session.commit()
        eligible_id = inc_eligible.id
        excluded_id = inc_excluded.id

    resp_eligible = await client.get(f"/incidents/{eligible_id}")
    assert resp_eligible.status_code == 200
    html_el = resp_eligible.text
    assert 'id="incident-geo-meta-card"' in html_el
    assert "지도 표시 대상" in html_el
    assert "지점 좌표 (exact)" in html_el
    assert "가제티어 기준 (official_gazetteer)" in html_el
    assert "검토 필요 플래그 없음" in html_el
    assert "javascript:alert" not in html_el

    resp_excluded = await client.get(f"/incidents/{excluded_id}")
    assert resp_excluded.status_code == 200
    html_ex = resp_excluded.text
    assert 'id="incident-geo-meta-card"' in html_ex
    assert "지도 제외: 비안보 일반 유형" in html_ex
    assert "https://example.org/briefing/1" in html_ex


@pytest.mark.anyio
async def test_dashboard_realtime_polling_hooks_for_sources_and_outbox(client):
    """Task S-04 / T15: Admin console (/admin) wires realtime ops polling while user dashboard (/) hides ops widgets."""
    user_resp = await client.get("/")
    assert user_resp.status_code == 200
    user_html = user_resp.text
    assert 'id="sources-freshness-tbody"' not in user_html
    assert 'id="outbox-card-pending"' not in user_html
    assert 'id="db-latency"' not in user_html

    resp = await client.get("/admin")
    assert resp.status_code == 200
    html = resp.text

    assert 'id="sources-freshness-tbody"' in html
    assert 'id="outbox-card-pending"' in html
    assert 'id="outbox-card-processing"' in html
    assert 'id="outbox-card-retry-wait"' in html
    assert 'id="outbox-card-sent"' in html
    assert 'id="outbox-card-dead-letter"' in html
    assert 'id="outbox-card-dead-letter-box"' in html
    assert 'id="poll-gauge-box"' in html
    assert 'id="poll-status-dot"' in html
    assert 'id="poll-last-updated"' in html
    assert "SSR 초기값" in html

    js_resp = await client.get("/static/js/dashboard.js")
    assert js_resp.status_code == 200
    js = js_resp.text
    assert "/api/v1/sources" in js
    assert "/api/v1/alerts/status" in js
    assert "renderSourcesFreshnessTable" in js
    assert "renderAlertOutboxCard" in js
    assert "updatePollingIndicator" in js
    assert "갱신 실패 (이전 수치 유지" in js
    assert "sources-freshness-tbody" in js
    assert "outbox-card-dead-letter" in js


