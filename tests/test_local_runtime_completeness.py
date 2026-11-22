"""Regression and completeness tests for local WarAlarm runtime execution paths."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import httpx
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_local_mock import FORBIDDEN_DEMO_DB, run_smoke  # noqa: E402
from war_alarm.api.app import create_app  # noqa: E402
from war_alarm.api.cache import InMemoryRedisClient, close_redis_client, create_redis_client  # noqa: E402
from war_alarm.api.deps import get_readonly_db_session  # noqa: E402
from war_alarm.backup.crypto import KeyringManager, encrypt_stream  # noqa: E402
from war_alarm.backup.dumper import resolve_pg_sslmode  # noqa: E402
from war_alarm.backup.restorer import (  # noqa: E402
    DisasterRecoveryRestorer,
    DrillVerificationFailedError,
    validate_pg_restore_exit,
)
from war_alarm.collector.seed import DEFAULT_OSINT_SOURCES, seed_default_sources  # noqa: E402
from war_alarm.config import Settings  # noqa: E402
from war_alarm.db.models import SourceState  # noqa: E402
from war_alarm.db.repositories import get_system_status_telemetry  # noqa: E402
from war_alarm.db.session import create_db_engine, create_session_factory, session_scope  # noqa: E402
from war_alarm.notifier.mock_adapter import MockNotificationAdapter  # noqa: E402
from war_alarm.notifier.worker import build_adapters_from_settings  # noqa: E402
from war_alarm.orchestrator import cli as orchestrator_cli  # noqa: E402


def _sqlite_settings(database_url: str, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "environment": "development",
        "database_url": database_url,
        "test_database_url": "postgresql+psycopg://localhost:5432/war_alarm_test",
        "restore_drill_database_url": "postgresql+psycopg://localhost:5433/war_alarm_drill_test",
        "alert_channels": ["mock"],
        "redis_cache_enabled": True,
        "redis_url": "memory://",
        "heartbeat_enabled": False,
        "fulltext_fetch_enabled": False,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_sqlite_alembic_upgrade_downgrade_roundtrip_and_fk_enforcement(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_roundtrip.db"
    db_url = f"sqlite:///{db_file}"

    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    alembic_command.upgrade(cfg, "head")
    settings = _sqlite_settings(db_url)
    engine = create_db_engine(settings)
    try:
        tables = set(inspect(engine).get_table_names())
        expected_tables = {
            "sources",
            "source_state",
            "source_records",
            "incidents",
            "incident_sources",
            "event_assessments",
            "alert_outbox",
            "alert_deliveries",
            "collection_runs",
        }
        assert expected_tables.issubset(tables)

        inspector = inspect(engine)
        assert "ix_source_state_next_poll_claim" in {
            idx["name"] for idx in inspector.get_indexes("source_state")
        }
        src_rec_indexes = {idx["name"] for idx in inspector.get_indexes("source_records")}
        assert {"ix_source_records_pending_retry", "ix_source_records_link_queue"}.issubset(
            src_rec_indexes
        )

        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as session:
            seeded = seed_default_sources(session)
            assert len(seeded) == len(DEFAULT_OSINT_SOURCES)

        # File SQLite engine must enforce FK constraints via PRAGMA foreign_keys=ON.
        with pytest.raises(IntegrityError):
            with session_scope(session_factory) as session:
                session.add(SourceState(source_id="nonexistent-source-id"))
    finally:
        engine.dispose()

    alembic_command.downgrade(cfg, "base")
    engine_after_down = create_db_engine(settings)
    try:
        tables_after_down = set(inspect(engine_after_down).get_table_names())
        assert "sources" not in tables_after_down
        assert "incidents" not in tables_after_down
    finally:
        engine_after_down.dispose()

    alembic_command.upgrade(cfg, "head")
    engine_reup = create_db_engine(settings)
    try:
        assert "incidents" in set(inspect(engine_reup).get_table_names())
    finally:
        engine_reup.dispose()


def test_create_db_engine_sqlite_in_memory_enables_foreign_keys() -> None:
    settings = _sqlite_settings("sqlite:///:memory:")
    engine = create_db_engine(settings)
    try:
        with engine.connect() as conn:
            fk_enabled = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
            conn.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
            conn.execute(text("INSERT INTO parent (id) VALUES (1)"))
            conn.commit()
        assert fk_enabled == 1

        # StaticPool preserves the same in-memory database across separate connections.
        with engine.connect() as conn2:
            count = conn2.execute(text("SELECT COUNT(*) FROM parent")).scalar_one()
        assert count == 1
    finally:
        engine.dispose()


def test_orchestrator_cli_tick_interval_with_frozen_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    base_settings = _sqlite_settings("sqlite:///:memory:")

    class _DummyOrchestrator:
        def __init__(self, settings: Settings, **kwargs: Any) -> None:
            captured["tick_interval"] = settings.scheduler_tick_interval_sec
            captured["settings_obj"] = settings

        def run_pending(self, wait: bool = True) -> list[Any]:
            captured["tick_called"] = wait
            return [SimpleNamespace(job_name="watchdog", status=SimpleNamespace(value="success"), duration_seconds=0.01, details={})]

    monkeypatch.setattr(orchestrator_cli, "get_settings", lambda: base_settings)
    monkeypatch.setattr(orchestrator_cli, "create_db_engine", lambda s: SimpleNamespace(dispose=lambda: None))
    monkeypatch.setattr(orchestrator_cli, "create_session_factory", lambda e: lambda: None)
    monkeypatch.setattr(orchestrator_cli, "PipelineOrchestrator", _DummyOrchestrator)

    exit_code = orchestrator_cli.main(["--once", "--tick-interval", "0.5"])
    assert exit_code == 0
    assert captured["tick_interval"] == pytest.approx(0.5)
    assert captured["tick_called"] is True


@pytest.mark.anyio
async def test_system_status_returns_503_unhealthy_when_select_1_fails(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'status_503.db'}"
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    class _BrokenSession:
        def execute(self, *args: Any, **kwargs: Any) -> Any:
            raise OperationalError("SELECT 1", {}, Exception("simulated DB outage"))

    direct = get_system_status_telemetry(_BrokenSession())  # type: ignore[arg-type]
    assert direct["status"] == "unhealthy"
    assert direct["database"]["status"] == "disconnected"
    assert direct["database"]["latency_ms"] is None

    app = create_app(_sqlite_settings(db_url))

    def _broken_dep():
        yield _BrokenSession()

    async with app.router.lifespan_context(app):
        app.dependency_overrides[get_readonly_db_session] = _broken_dep
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.get("/api/v1/status")
        finally:
            app.dependency_overrides.clear()

    assert resp.status_code == 503
    payload = resp.json()
    assert payload["status"] == "unhealthy"
    assert payload["database"]["status"] == "disconnected"
    assert payload["database"]["latency_ms"] is None


def test_build_adapters_from_settings_mock_adapter_nonprod_vs_production() -> None:
    dev_cfg = _sqlite_settings("sqlite:///:memory:", environment="development", alert_channels=["mock"])
    dev_adapters = build_adapters_from_settings(dev_cfg)
    assert "mock" in dev_adapters
    assert isinstance(dev_adapters["mock"], MockNotificationAdapter)

    prod_cfg = _sqlite_settings("sqlite:///:memory:", environment="production", alert_channels=["mock"])
    prod_adapters = build_adapters_from_settings(prod_cfg)
    assert "mock" not in prod_adapters


def test_create_redis_client_memory_scheme_nonprod_vs_production() -> None:
    dev_cfg = _sqlite_settings("sqlite:///:memory:", environment="development", redis_url="memory://")
    client = create_redis_client(dev_cfg)
    assert isinstance(client, InMemoryRedisClient)
    try:
        client.set("map:key", '{"ok":true}', ex=60)
        assert client.get("map:key") == '{"ok":true}'
    finally:
        close_redis_client(client)

    prod_cfg = _sqlite_settings("sqlite:///:memory:", environment="production", redis_url="memory://")
    assert create_redis_client(prod_cfg) is None


def test_run_local_mock_smoke_end_to_end(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        run_smoke(db_path=FORBIDDEN_DEMO_DB)

    summary = run_smoke(db_path=tmp_path / "e2e_mock.db", reset_db=True)
    pipeline = summary["pipeline"]
    http = summary["http"]

    expected_total_sources = len(DEFAULT_OSINT_SOURCES)
    expected_enabled_sources = sum(
        1 for spec in DEFAULT_OSINT_SOURCES if spec.get("is_enabled", True)
    )
    assert pipeline["seeded_sources_count"] == expected_total_sources
    assert pipeline["collection_executed"] == 1
    assert pipeline["db_counts"]["collection_runs"] == expected_enabled_sources
    assert pipeline["db_counts"]["incidents"] >= 2
    assert pipeline["db_counts"]["map_eligible_incidents"] >= 2
    assert pipeline["alerts_sent"] >= 1
    assert pipeline["db_counts"]["alert_deliveries"] >= 1
    assert pipeline["watchdog_status"] == "success"

    assert http["health_live"] == "alive"
    assert http["health_ready"] == "ready"
    assert http["system_status"] in {"healthy", "degraded"}
    assert http["database_status"] == "connected"
    assert http["sources_returned"] == expected_total_sources
    assert http["incidents_returned"] >= 2
    assert http["map_incidents_returned"] >= 1
    assert http["map_cache_headers"] == ["miss", "hit"]


def test_postgres_offline_alembic_upgrade_and_downgrade_sql_generation() -> None:
    upgrade_buf = io.StringIO()
    downgrade_buf = io.StringIO()
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://u:p@localhost:5432/war_alarm")

    with contextlib.redirect_stdout(upgrade_buf):
        alembic_command.upgrade(cfg, "head", sql=True)
    with contextlib.redirect_stdout(downgrade_buf):
        alembic_command.downgrade(cfg, "head:base", sql=True)

    upgrade_sql = upgrade_buf.getvalue()
    downgrade_sql = downgrade_buf.getvalue()
    assert "CREATE TABLE incidents" in upgrade_sql
    assert "ix_source_state_next_poll_claim" in upgrade_sql
    assert "DROP INDEX ix_source_state_next_poll_claim" in downgrade_sql
    assert "DROP TABLE incidents" in downgrade_sql


def test_resolve_pg_sslmode_for_compose_external_and_explicit_urls() -> None:
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@localhost:5432/war_alarm") == "prefer"
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@127.0.0.1:5432/war_alarm") == "prefer"
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@db:5432/war_alarm") == "prefer"
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@postgres:5432/war_alarm") == "prefer"
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@10.30.2.12:5432/war_alarm") == "require"
    assert resolve_pg_sslmode("postgresql+psycopg://u:p@pg.internal:5432/war_alarm") == "require"
    assert (
        resolve_pg_sslmode("postgresql+psycopg://u:p@db:5432/war_alarm?sslmode=require")
        == "require"
    )
    assert (
        resolve_pg_sslmode("postgresql+psycopg://u:p@10.30.2.12:5432/war_alarm?sslmode=disable")
        == "disable"
    )
    with pytest.raises(ValueError, match="Unsupported PostgreSQL sslmode"):
        resolve_pg_sslmode("postgresql+psycopg://u:p@db:5432/war_alarm?sslmode=invalid_mode")


def test_restorer_popen_closes_stdin_before_communicate(tmp_path: Path) -> None:
    """Verify real Popen restore path closes stdin without ValueError during communicate()."""
    master_key = bytes(range(32))
    km = KeyringManager(primary_key=master_key, use_os_keyring=False)
    plaintext = b"-- synthetic custom-format payload --\nSELECT 1;\n"

    backup_id = "backup_popen_regression"
    enc_path = tmp_path / f"{backup_id}.enc"
    meta_path = tmp_path / f"{backup_id}.meta.json"
    with open(enc_path, "wb") as enc_out:
        pt_sha, ct_sha, pt_len, ct_len = encrypt_stream(
            io.BytesIO(plaintext),
            enc_out,
            master_key,
        )
    meta_path.write_text(
        json.dumps({
            "backup_id": backup_id,
            "plaintext_sha256": pt_sha,
            "ciphertext_sha256": ct_sha,
            "plaintext_bytes": pt_len,
            "ciphertext_bytes": ct_len,
        }),
        encoding="utf-8",
    )

    captured_dump = tmp_path / "captured.dump"
    captured_meta = tmp_path / "captured.json"
    fake_restore = tmp_path / "fake_pg_restore.py"
    fake_restore.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(captured_dump)!r}).write_bytes(sys.stdin.buffer.read())\n"
        f"pathlib.Path({str(captured_meta)!r}).write_text(json.dumps({{'PGSSLMODE': os.environ.get('PGSSLMODE'), 'argv': sys.argv[1:]}}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    os.chmod(fake_restore, stat.S_IRWXU)

    fake_conn = MagicMock()

    def _fake_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        result = MagicMock()
        if "alembic_version" in str(stmt):
            result.scalar.return_value = "0009_t13_incident_event_time"
        else:
            result.mappings.return_value.one.return_value = {
                "tables_verified": True,
                "sequences_verified": True,
                "schema_verified": True,
            }
        return result

    fake_conn.execute.side_effect = _fake_execute
    fake_engine = MagicMock()
    fake_engine.connect.return_value.__enter__.return_value = fake_conn

    restorer = DisasterRecoveryRestorer(
        keyring_manager=km,
        drill_database_url="postgresql+psycopg://u:p@db:5432/war_alarm_drill_test",
        operational_database_url="postgresql+psycopg://u:p@prod.internal:5432/war_alarm",
        restore_command_path=str(fake_restore),
        expected_drill_cluster_id="drill-cluster-1",
        operational_cluster_id="op-cluster-1",
        server_isolation_verifier=lambda _conn, _op_db: None,
    )

    with patch("war_alarm.backup.restorer.create_engine", return_value=fake_engine):
        report = restorer.restore_and_verify(
            backup_id,
            tmp_path,
            allow_destructive_restore=True,
            drop_after_drill=False,
        )

    assert report.status == "success"
    assert report.ciphertext_verified is True
    assert report.plaintext_verified is True
    assert report.tables_verified is True
    assert report.sequences_verified is True
    assert report.schema_verified is True
    assert report.alembic_version == "0009_t13_incident_event_time"
    assert captured_dump.read_bytes() == plaintext
    captured_env = json.loads(captured_meta.read_text(encoding="utf-8"))
    assert captured_env["PGSSLMODE"] == "prefer"
    assert captured_env["argv"][-2:] == ["-d", "war_alarm_drill_test"]


def test_validate_pg_restore_exit_fail_closed_and_allowlisted_warnings() -> None:
    """Reject non-zero pg_restore exits unless every error matches strict benign allowlist."""
    assert validate_pg_restore_exit(0, "") == []

    benign_pg17 = (
        'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
        "Command was: SET transaction_timeout = 0;\n"
        "pg_restore: warning: errors ignored on restore: 1\n"
    )
    assert validate_pg_restore_exit(1, benign_pg17) == ["pg17_transaction_timeout_guc"]

    # Mixed benign + real error MUST fail closed.
    mixed = (
        'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
        "Command was: SET transaction_timeout = 0;\n"
        "pg_restore: error: could not execute query: ERROR:  permission denied for table incidents\n"
        "Command was: COPY public.incidents (id) FROM stdin;\n"
        "pg_restore: warning: errors ignored on restore: 2\n"
    )
    with pytest.raises(DrillVerificationFailedError, match="unallowlisted restore error"):
        validate_pg_restore_exit(1, mixed)

    # Corrupt/unparsed lines alongside spoofed summary count=1 MUST fail closed.
    spoofed = (
        'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
        "Command was: SET transaction_timeout = 0;\n"
        "FATAL:  terminating connection due to administrator command\n"
        "pg_restore: warning: errors ignored on restore: 1\n"
    )
    with pytest.raises(DrillVerificationFailedError, match="non-allowlisted diagnostic"):
        validate_pg_restore_exit(1, spoofed)

    # Fatal exit without errors-ignored summary, empty stderr, or exit code >= 2 MUST fail closed,
    # while redacting credentials passed via extra_secrets.
    secret_pw = "SuperSecretDrillPw123"
    with pytest.raises(DrillVerificationFailedError) as exc_info:
        validate_pg_restore_exit(
            1,
            f"pg_restore: error: connection with password {secret_pw} failed\n",
            extra_secrets=[secret_pw],
        )
    assert secret_pw not in str(exc_info.value)
    assert "***REDACTED***" in str(exc_info.value)

    with pytest.raises(DrillVerificationFailedError, match="without stderr output"):
        validate_pg_restore_exit(1, "   \n")

    with pytest.raises(DrillVerificationFailedError, match="exit code 2"):
        validate_pg_restore_exit(2, benign_pg17)

    with pytest.raises(DrillVerificationFailedError, match="exit code -9"):
        validate_pg_restore_exit(-9, "")


def test_restorer_popen_fails_on_unallowlisted_pg_restore_error_and_permits_allowlisted(
    tmp_path: Path,
) -> None:
    """Verify DisasterRecoveryRestorer aborts before catalog audit on non-allowlisted stderr."""
    master_key = bytes(range(32))
    km = KeyringManager(primary_key=master_key, use_os_keyring=False)
    plaintext = b"-- synthetic dump --\n"

    backup_id = "backup_exit_classification"
    with open(tmp_path / f"{backup_id}.enc", "wb") as enc_out:
        pt_sha, ct_sha, pt_len, ct_len = encrypt_stream(
            io.BytesIO(plaintext),
            enc_out,
            master_key,
        )
    (tmp_path / f"{backup_id}.meta.json").write_text(
        json.dumps({
            "backup_id": backup_id,
            "plaintext_sha256": pt_sha,
            "ciphertext_sha256": ct_sha,
            "plaintext_bytes": pt_len,
            "ciphertext_bytes": ct_len,
        }),
        encoding="utf-8",
    )

    failing_script = tmp_path / "fail_pg_restore.py"
    failing_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        "sys.stderr.write(\n"
        "    'pg_restore: error: could not execute query: ERROR:  relation \"incidents\" does not exist\\n'\n"
        "    'Command was: COPY public.incidents (id) FROM stdin;\\n'\n"
        "    'pg_restore: warning: errors ignored on restore: 1\\n'\n"
        ")\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    os.chmod(failing_script, stat.S_IRWXU)

    audit_engine = MagicMock()
    failing_restorer = DisasterRecoveryRestorer(
        keyring_manager=km,
        drill_database_url="postgresql+psycopg://u:p@db:5432/war_alarm_drill_test",
        operational_database_url="postgresql+psycopg://u:p@prod.internal:5432/war_alarm",
        restore_command_path=str(failing_script),
        expected_drill_cluster_id="drill-cluster-1",
        operational_cluster_id="op-cluster-1",
        server_isolation_verifier=lambda _conn, _op_db: None,
    )

    with patch("war_alarm.backup.restorer.create_engine", return_value=audit_engine):
        with pytest.raises(DrillVerificationFailedError, match="unallowlisted restore error"):
            failing_restorer.restore_and_verify(
                backup_id,
                tmp_path,
                allow_destructive_restore=True,
                drop_after_drill=False,
            )

    # Pre-restore server isolation connected once, but post-restore catalog audit MUST NOT run.
    assert audit_engine.connect.call_count == 1

    benign_script = tmp_path / "benign_pg17_restore.py"
    benign_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        "sys.stderr.write(\n"
        "    'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter \"transaction_timeout\"\\n'\n"
        "    'Command was: SET transaction_timeout = 0;\\n'\n"
        "    'pg_restore: warning: errors ignored on restore: 1\\n'\n"
        ")\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    os.chmod(benign_script, stat.S_IRWXU)

    fake_conn = MagicMock()

    def _fake_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        result = MagicMock()
        if "alembic_version" in str(stmt):
            result.scalar.return_value = "0009_t13_incident_event_time"
        else:
            result.mappings.return_value.one.return_value = {
                "tables_verified": True,
                "sequences_verified": True,
                "schema_verified": True,
            }
        return result

    fake_conn.execute.side_effect = _fake_execute
    ok_engine = MagicMock()
    ok_engine.connect.return_value.__enter__.return_value = fake_conn

    benign_restorer = DisasterRecoveryRestorer(
        keyring_manager=km,
        drill_database_url="postgresql+psycopg://u:p@db:5432/war_alarm_drill_test",
        operational_database_url="postgresql+psycopg://u:p@prod.internal:5432/war_alarm",
        restore_command_path=str(benign_script),
        expected_drill_cluster_id="drill-cluster-1",
        operational_cluster_id="op-cluster-1",
        server_isolation_verifier=lambda _conn, _op_db: None,
    )

    with patch("war_alarm.backup.restorer.create_engine", return_value=ok_engine):
        report = benign_restorer.restore_and_verify(
            backup_id,
            tmp_path,
            allow_destructive_restore=True,
            drop_after_drill=False,
        )
    assert report.status == "success"
    assert report.tables_verified is True


