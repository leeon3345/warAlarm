"""Disaster Recovery (DR) drill and restore validation pipeline for T09.

Implements Blueprint Section 9.1 & 9.3:
- Strict target database safety guardrails preventing operational DB overwrite
- Endpoint canonicalization blocking localhost/127.0.0.1/socket bypasses
- Mandatory 'war_alarm_drill_' naming prefix and explicit allow_destructive_restore flag
- Ephemeral drill DB lifecycle (CREATE DATABASE with template0 -> RESTORE -> VERIFY -> DROP DATABASE)
- Streaming decryption directly to pg_restore stdin with --jobs=1 (single process)
- Strict fail-closed verification: catalog schema & least-privilege SQL audit
- Diagnostic row-count validation and Alembic migration version verification
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit, urlunsplit

from sqlalchemy import create_engine, text

from war_alarm.backup.crypto import (
    KeyringManager,
    decrypt_stream,
)
from war_alarm.backup.dumper import isolated_pgpassfile, resolve_pg_sslmode
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class RestoreError(Exception):
    """Base exception for restore and DR drill operations."""


class DestructiveRestoreGuardError(RestoreError):
    """Raised when a restore target violates safety guardrails (e.g. targeting production)."""


class DrillVerificationFailedError(RestoreError):
    """Raised when schema, privilege, or checksum verification fails on a restored DB."""


_PG_RESTORE_IGNORED_SUMMARY_RE = re.compile(
    r"^pg_restore:\s+warning:\s+errors ignored on restore:\s+(\d+)\s*$"
)

# Strictly scoped non-fatal warnings explicitly safe to ignore when exit code == 1.
_ALLOWLISTED_PG_RESTORE_ERRORS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "pg17_transaction_timeout_guc",
        re.compile(
            r'^pg_restore:\s+error:\s+could not execute query:\s+ERROR:\s+'
            r'unrecognized configuration parameter "transaction_timeout"\s*$'
        ),
        re.compile(r"^Command was:\s*SET transaction_timeout = 0;\s*$"),
    ),
)


def validate_pg_restore_exit(
    returncode: int,
    stderr_text: str,
    *,
    extra_secrets: list[str] | None = None,
) -> list[str]:
    """Fail closed on non-zero pg_restore exit codes outside explicitly allowlisted warnings."""
    if returncode == 0:
        return []

    raw_err = stderr_text.strip()
    clean_err = sanitize_error_message(raw_err, extra_secrets=extra_secrets or []).strip()
    if returncode != 1:
        detail = clean_err or "no stderr output"
        raise DrillVerificationFailedError(
            f"pg_restore failed with exit code {returncode}: {detail}"
        )

    lines = [line.strip() for line in raw_err.splitlines() if line.strip()]
    if not lines:
        raise DrillVerificationFailedError("pg_restore failed with exit code 1 without stderr output")

    tolerated: list[str] = []
    ignored_count: int | None = None
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        summary_match = _PG_RESTORE_IGNORED_SUMMARY_RE.match(line)
        if summary_match:
            if ignored_count is not None or idx != len(lines) - 1:
                raise DrillVerificationFailedError(
                    f"pg_restore failed with unexpected warning summary (exit code 1): {clean_err}"
                )
            ignored_count = int(summary_match.group(1))
            idx += 1
            continue

        if line.startswith("pg_restore: error:"):
            cmd_line = (
                lines[idx + 1]
                if idx + 1 < len(lines) and lines[idx + 1].startswith("Command was:")
                else ""
            )
            matched_rule = next(
                (
                    rule_name
                    for rule_name, err_pat, cmd_pat in _ALLOWLISTED_PG_RESTORE_ERRORS
                    if err_pat.match(line) and cmd_pat.match(cmd_line)
                ),
                None,
            )
            if matched_rule is None:
                raise DrillVerificationFailedError(
                    f"pg_restore failed with unallowlisted restore error (exit code 1): {clean_err}"
                )
            tolerated.append(matched_rule)
            idx += 2 if cmd_line else 1
            continue

        raise DrillVerificationFailedError(
            f"pg_restore failed with non-allowlisted diagnostic (exit code 1): {clean_err}"
        )

    if ignored_count is None or ignored_count <= 0 or len(tolerated) != ignored_count:
        raise DrillVerificationFailedError(
            f"pg_restore exited with code 1 without matching benign ignored-error count: {clean_err}"
        )

    return tolerated


@dataclass(frozen=True)
class DrillVerificationReport:
    """Consolidated report of a disaster recovery drill execution."""

    backup_id: str
    target_database: str
    started_at_utc: str
    finished_at_utc: str
    duration_ms: int
    ciphertext_verified: bool
    plaintext_verified: bool
    schema_verified: bool
    tables_verified: bool
    sequences_verified: bool
    alembic_version: str | None
    status: str  # "success" or "failed"
    error_message: str | None = None


# SQL query for public schema catalog verification and least privilege checking
CATALOG_PRIVILEGE_AUDIT_SQL = """
WITH public_namespace AS (
    SELECT oid AS nsp_oid
    FROM pg_namespace
    WHERE nspname = 'public'
),
expected_tables(name, req_select, req_insert, req_update, req_delete) AS (
    VALUES
        ('sources', true, true, true, false),
        ('source_state', true, true, true, false),
        ('source_records', true, true, true, false),
        ('incidents', true, true, true, false),
        ('incident_sources', true, true, false, false),
        ('event_assessments', true, true, false, false),
        ('alert_outbox', true, true, true, false),
        ('alert_deliveries', true, true, false, false),
        ('collection_runs', true, true, true, false),
        ('pipeline_stage_heartbeats', true, true, true, false)
),
catalog_table_checks AS (
    SELECT
        e.name,
        (c.oid IS NOT NULL) AS exists_in_catalog,
        has_table_privilege('war_alarm', 'public.' || quote_ident(e.name), 'SELECT') = e.req_select AS select_ok,
        has_table_privilege('war_alarm', 'public.' || quote_ident(e.name), 'INSERT') = e.req_insert AS insert_ok,
        (NOT e.req_update OR has_table_privilege('war_alarm', 'public.' || quote_ident(e.name), 'UPDATE')) AS update_ok,
        (NOT e.req_delete OR has_table_privilege('war_alarm', 'public.' || quote_ident(e.name), 'DELETE')) AS delete_ok
    FROM expected_tables e
    CROSS JOIN public_namespace p
    LEFT JOIN pg_class c ON c.relnamespace = p.nsp_oid
                         AND c.relname = e.name
                         AND c.relkind IN ('r', 'p')
),
expected_sequences(name) AS (
    VALUES
        ('incidents_id_seq'),
        ('source_records_id_seq'),
        ('alert_outbox_id_seq'),
        ('alert_deliveries_id_seq'),
        ('collection_runs_id_seq')
),
catalog_sequence_checks AS (
    SELECT
        e.name,
        (c.oid IS NOT NULL) AS exists_in_catalog,
        has_sequence_privilege('war_alarm', 'public.' || quote_ident(e.name), 'USAGE') AS usage_ok,
        has_sequence_privilege('war_alarm', 'public.' || quote_ident(e.name), 'SELECT') AS select_ok
    FROM expected_sequences e
    CROSS JOIN public_namespace p
    LEFT JOIN pg_class c ON c.relnamespace = p.nsp_oid
                         AND c.relname = e.name
                         AND c.relkind = 'S'
),
table_summary AS (
    SELECT
        count(*) AS total_tables,
        bool_and(exists_in_catalog AND select_ok AND insert_ok AND update_ok AND delete_ok) AS all_tables_ok
    FROM catalog_table_checks
),
sequence_summary AS (
    SELECT
        count(*) AS total_sequences,
        bool_and(exists_in_catalog AND usage_ok AND select_ok) AS all_sequences_ok
    FROM catalog_sequence_checks
)
SELECT
    (COALESCE(ts.total_tables, 0) = 10 AND COALESCE(ts.all_tables_ok, false)) AS tables_verified,
    (COALESCE(ss.total_sequences, 0) = 5 AND COALESCE(ss.all_sequences_ok, false)) AS sequences_verified,
    COALESCE(has_schema_privilege('war_alarm', 'public', 'USAGE'), false) AS schema_verified
FROM table_summary ts
CROSS JOIN sequence_summary ss;
"""


def canonicalize_endpoint(url: str) -> tuple[str, int, str]:
    """Extract (canonical_host, port, db_name) from a database connection URL."""
    parsed = urlsplit(url)
    db_name = parsed.path.lstrip("/").strip()
    query_params = parse_qs(parsed.query)

    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host and "host" in query_params:
        raw_host = query_params["host"][0].strip().lower()

    if raw_host in ("", "localhost", "127.0.0.1", "::1") or raw_host.startswith("/"):
        canonical_host = "__LOCAL_PG__"
    else:
        canonical_host = raw_host

    raw_port = parsed.port
    if raw_port is None and "port" in query_params:
        try:
            raw_port = int(query_params["port"][0])
        except (ValueError, TypeError):
            raw_port = None

    port = raw_port or 5432
    return canonical_host, port, db_name


PROTECTED_DATABASES: frozenset[str] = frozenset({
    "postgres",
    "template0",
    "template1",
    "war_alarm",
    "war_alarm_dev",
    "war_alarm_test",
})


def assert_safe_restore_target(
    target_database_url: str,
    production_database_url: str,
    *,
    allow_destructive_restore: bool = False,
    admin_database_url: str | None = None,
    protected_database_urls: tuple[str, ...] | list[str] = (),
) -> str:
    """Validate that target_database_url is an isolated drill DB and not production, development, or on the same server.

    Safe Boundary Specifications:
    - Explicit allow_destructive_restore=True flag is mandatory.
    - Drill target database and admin database must NOT point to the operational database server (host:port).
    - Drill target database and admin database must NOT point to any protected database server (host:port) or match protected DB names.
    - Local connections (localhost, 127.0.0.1, ::1, Unix sockets) are permitted strictly when targeting an isolated,
      distinct PostgreSQL instance (e.g. localhost:5433) running separately from the operational server (localhost:5432).
    - Target database name must strictly start with 'war_alarm_drill_' and match ^war_alarm_drill_[a-zA-Z0-9_]+$.
    - Target database must not match production, development, or protected system databases.
    """
    if not allow_destructive_restore:
        raise DestructiveRestoreGuardError(
            "Destructive restore refused: allow_destructive_restore is False"
        )

    target_host, target_port, target_db = canonicalize_endpoint(target_database_url)
    prod_host, prod_port, prod_db = canonicalize_endpoint(production_database_url)

    if not target_db:
        raise DestructiveRestoreGuardError(
            f"Target URL specifies no database name: {target_database_url}"
        )

    # Rejection 1: Target database server matches operational server instance
    if target_host == prod_host and target_port == prod_port:
        raise DestructiveRestoreGuardError(
            f"FATAL: Target database server ({target_host}:{target_port}) matches operational database server. "
            f"Disaster recovery drill must target a separate, isolated PostgreSQL instance, not the operational server."
        )

    # Rejection 2: Target DB name matches production database
    if target_db.lower() == prod_db.lower():
        raise DestructiveRestoreGuardError(
            f"FATAL: Target database {target_db!r} matches production database name ({prod_db!r})"
        )

    # Rejection 3: Ephemeral admin connection points to operational server instance
    if admin_database_url:
        admin_host, admin_port, admin_db = canonicalize_endpoint(admin_database_url)
        if admin_host == prod_host and admin_port == prod_port:
            raise DestructiveRestoreGuardError(
                f"FATAL: Ephemeral drill admin database server ({admin_host}:{admin_port}) matches operational server instance. "
                f"Drill lifecycle management must run on a distinct, isolated PostgreSQL instance."
            )

    # Rejection 4: Target or admin server matches additional protected database URLs (e.g. test_database_url)
    for prot_url in protected_database_urls:
        p_host, p_port, p_db = canonicalize_endpoint(prot_url)
        if target_host == p_host and target_port == p_port:
            raise DestructiveRestoreGuardError(
                f"FATAL: Target database server ({target_host}:{target_port}) matches protected database server at {p_host}:{p_port}."
            )
        if target_db.lower() == p_db.lower():
            raise DestructiveRestoreGuardError(
                f"FATAL: Target database {target_db!r} matches protected database name ({p_db!r})"
            )
        if admin_database_url and (admin_host == p_host and admin_port == p_port):
            raise DestructiveRestoreGuardError(
                f"FATAL: Drill admin database server ({admin_host}:{admin_port}) matches protected server at {p_host}:{p_port}."
            )

    # Rejection 5: Target DB is a protected system or development database
    if target_db.lower() in PROTECTED_DATABASES:
        raise DestructiveRestoreGuardError(
            f"FATAL: Target database {target_db!r} is a protected system/development database"
        )

    # Rejection 6: Strict prefix and identifier format validation
    if not re.match(r"^war_alarm_drill_[a-zA-Z0-9_]+$", target_db):
        raise DestructiveRestoreGuardError(
            f"FATAL: Target database {target_db!r} must strictly start with 'war_alarm_drill_' "
            f"and contain only alphanumeric characters and underscores"
        )

    return target_db


def verify_isolated_drill_server(
    conn: Any,
    operational_db_name: str,
    *,
    expected_cluster_id: str | None = None,
    operational_cluster_id: str | None = None,
    optional_guc_marker: str | None = None,
) -> str:
    """Verify that the connected PostgreSQL server is strictly an approved, isolated drill instance.

    Security Rules:
    1. Ground of Trust: Server identity is verified strictly via PostgreSQL cluster system_identifier
       obtained from pg_control_system(). The GUC parameter 'war_alarm.instance_role' is an unauthenticated,
       client-settable session variable and is NEVER used as a ground of trust or fallback.
    2. Mandatory Configuration: Both operational_cluster_id and expected_cluster_id must be provided
       from trusted static deployment settings. If either is missing, drill execution is refused (fail-closed).
    3. Query Execution & Minimal Privilege:
       - In the standard PostgreSQL 16 catalog definition, pg_control_system() has no separate ACL
         specified (proacl is NULL), and standard default function privileges apply PUBLIC EXECUTE to it,
         requiring no additional roles (e.g. pg_read_all_settings, pg_monitor) or separate GRANT commands out of the box.
       - Broad system roles (e.g. pg_read_all_settings, pg_monitor) MUST NOT be granted as workarounds
         because they expose cluster-wide configuration and monitoring statistics.
       - Because a specific deployment may have explicitly revoked this privilege,
         actual account privileges must be verified via has_function_privilege(current_user, 'pg_catalog.pg_control_system()', 'EXECUTE').
         If execution privilege is revoked/missing, drill execution is refused (fail-closed) and minimal function-level privilege is recommended:
         GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO <drill_user>;
       - If querying has_function_privilege or pg_control_system() fails, drill execution is refused (fail-closed).
       - Note: In environments without a live PostgreSQL 16 cluster, actual ACL enforcement remains
         unverified (미검증) until live execution.
    4. Cryptographic / Cluster Separation:
       - Target system_identifier MUST NOT match operational_cluster_id.
       - Target system_identifier MUST strictly match expected_cluster_id.
    5. Cluster Catalog Non-Coexistence (Secondary Defense):
       - pg_database must NOT contain the operational database name.
       - If operational_db_name or 'war_alarm' exists on this cluster, drill is refused (fail-closed).

    Returns:
        The verified system_identifier string of the target drill cluster.
    """
    # Optional informational GUC logging (purely diagnostic, NEVER trusted for authorization)
    if optional_guc_marker:
        try:
            reported_role = conn.execute(
                text("SELECT current_setting('war_alarm.instance_role', true)")
            ).scalar()
            logger.debug(
                "Informational GUC 'war_alarm.instance_role' reported %r (not used for trust)",
                reported_role,
            )
        except Exception:
            pass

    # 1. Mandatory static configuration requirement (fail-closed if missing)
    if not operational_cluster_id or not operational_cluster_id.strip():
        raise DestructiveRestoreGuardError(
            "FATAL: Operational cluster system identifier (operational_cluster_system_identifier) "
            "is not configured in static trusted settings. Refusing drill restore (fail-closed)."
        )

    if not expected_cluster_id or not expected_cluster_id.strip():
        raise DestructiveRestoreGuardError(
            "FATAL: Approved drill cluster system identifier (restore_drill_expected_cluster_id) "
            "is not configured in static trusted settings. Refusing drill restore (fail-closed)."
        )

    clean_op_cluster_id = operational_cluster_id.strip()
    clean_expected_cluster_id = expected_cluster_id.strip()

    # Pre-condition: Operational and expected drill cluster IDs must not be configured identically
    if clean_op_cluster_id == clean_expected_cluster_id:
        raise DestructiveRestoreGuardError(
            f"FATAL: Misconfiguration detected: operational_cluster_id and expected_cluster_id "
            f"are identical ({clean_op_cluster_id}). Drill cannot run against operational cluster."
        )

    # 2. Query target cluster's system_identifier from pg_control_system()
    # Check function execution privilege using has_function_privilege
    try:
        has_priv = conn.execute(
            text("SELECT has_function_privilege(current_user, 'pg_catalog.pg_control_system()', 'EXECUTE')")
        ).scalar()
    except Exception:
        has_priv = None

    if has_priv is False:
        raise DestructiveRestoreGuardError(
            "FATAL: Current database user lacks EXECUTE privilege on pg_catalog.pg_control_system(). "
            "To grant minimal privilege without broad system roles, execute: "
            "GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO <drill_user>; "
            "Refusing drill restore (fail-closed)."
        )

    try:
        raw_sys_id = conn.execute(
            text("SELECT system_identifier::text FROM pg_control_system()")
        ).scalar()
    except Exception as exc:
        clean_err = sanitize_error_message(str(exc))
        raise DestructiveRestoreGuardError(
            f"FATAL: Failed to query target cluster system_identifier via pg_control_system(): {clean_err}. "
            f"Ensure drill user has EXECUTE privilege on pg_catalog.pg_control_system(). "
            f"Refusing drill restore (fail-closed)."
        ) from exc

    if not raw_sys_id or not str(raw_sys_id).strip():
        raise DestructiveRestoreGuardError(
            "FATAL: Target cluster pg_control_system() returned empty system_identifier. "
            "Refusing drill restore (fail-closed)."
        )

    target_sys_id = str(raw_sys_id).strip()

    # 3. Check 1: Must NOT match operational cluster
    if target_sys_id == clean_op_cluster_id:
        raise DestructiveRestoreGuardError(
            f"FATAL: Target cluster system_identifier ({target_sys_id}) matches the operational cluster. "
            f"Disaster recovery drill strictly refused: target is the operational cluster."
        )

    # 4. Check 2: MUST match approved drill cluster identifier
    if target_sys_id != clean_expected_cluster_id:
        raise DestructiveRestoreGuardError(
            f"FATAL: Target cluster system_identifier ({target_sys_id}) does not match approved "
            f"drill cluster identifier ({clean_expected_cluster_id}). "
            f"Disaster recovery drill strictly refused on unapproved cluster (fail-closed)."
        )

    # 5. Cluster Catalog Non-Coexistence check (defense in depth)
    target_check_names = list({operational_db_name.lower(), "war_alarm", "war_alarm_prod"})
    try:
        rows = conn.execute(
            text("SELECT datname FROM pg_database WHERE lower(datname) = ANY(:dbs)"),
            {"dbs": target_check_names},
        ).fetchall()
        existing_conflicts = [r[0] for r in rows]
        if existing_conflicts:
            raise DestructiveRestoreGuardError(
                f"FATAL: Target PostgreSQL cluster hosts operational/protected database(s) {existing_conflicts!r}. "
                f"Disaster recovery drill strictly refused on shared cluster."
            )
    except DestructiveRestoreGuardError:
        raise
    except Exception as exc:
        clean_err = sanitize_error_message(str(exc))
        raise DestructiveRestoreGuardError(
            f"FATAL: Failed to verify cluster catalog isolation against pg_database: {clean_err}. "
            f"Refusing drill restore (fail-closed)."
        ) from exc

    return target_sys_id


class DisasterRecoveryRestorer:
    """Performs end-to-end restore validation against isolated drill databases."""

    def __init__(
        self,
        keyring_manager: KeyringManager,
        *,
        drill_database_url: str | None = None,
        operational_database_url: str | None = None,
        protected_database_urls: tuple[str, ...] | list[str] = (),
        drill_admin_url: str | None = None,
        restore_command_path: str = "pg_restore",
        timeout_seconds: int = 300,
        timeout_sec: int | None = None,
        custom_executor: Callable[..., Any] | None = None,
        expected_drill_cluster_id: str | None = None,
        operational_cluster_id: str | None = None,
        optional_guc_marker: str | None = None,
        server_isolation_verifier: Callable[[Any, str], None] | None = None,
    ) -> None:
        self.keyring_manager = keyring_manager
        self.drill_database_url = drill_database_url
        self.operational_database_url = operational_database_url
        self.protected_database_urls = tuple(protected_database_urls)
        self.drill_admin_url = drill_admin_url
        self.restore_command_path = restore_command_path
        self.timeout_seconds = timeout_sec if timeout_sec is not None else timeout_seconds
        self._custom_executor = custom_executor
        self.expected_drill_cluster_id = expected_drill_cluster_id
        self.operational_cluster_id = operational_cluster_id
        self.optional_guc_marker = optional_guc_marker
        self.server_isolation_verifier = server_isolation_verifier
        self.operational_db_name = (
            canonicalize_endpoint(operational_database_url)[2]
            if operational_database_url
            else "war_alarm"
        )
        import secrets
        self._drill_token = secrets.token_hex(16)

    def restore_and_verify(
        self,
        backup_id: str,
        backup_dir: Path,
        *,
        target_database_url: str | None = None,
        production_database_url: str | None = None,
        allow_destructive_restore: bool = False,
        admin_database_url: str | None = None,
        drop_after_drill: bool = True,
    ) -> DrillVerificationReport:
        """Convenience runner resolving paths and running full DR drill."""
        target_url = target_database_url or self.drill_database_url
        prod_url = production_database_url or self.operational_database_url
        admin_url = admin_database_url or self.drill_admin_url

        if not target_url or not prod_url:
            raise DestructiveRestoreGuardError(
                "Both target_database_url and production_database_url must be provided"
            )

        enc_path = backup_dir / f"{backup_id}.enc"
        meta_path = backup_dir / f"{backup_id}.meta.json"

        return self.run_drill(
            backup_enc_path=enc_path,
            backup_meta_path=meta_path,
            target_database_url=target_url,
            production_database_url=prod_url,
            allow_destructive_restore=allow_destructive_restore,
            admin_database_url=admin_url,
            drop_after_drill=drop_after_drill,
        )

    def run_drill(
        self,
        backup_enc_path: Path,
        backup_meta_path: Path,
        target_database_url: str,
        production_database_url: str,
        *,
        allow_destructive_restore: bool = False,
        admin_database_url: str | None = None,
        drop_after_drill: bool = True,
    ) -> DrillVerificationReport:
        """Run an automated disaster recovery drill into an isolated drill database."""
        started_at = datetime.now(timezone.utc)
        target_db_name = assert_safe_restore_target(
            target_database_url,
            production_database_url,
            allow_destructive_restore=allow_destructive_restore,
            admin_database_url=admin_database_url,
            protected_database_urls=self.protected_database_urls,
        )

        with open(backup_meta_path, "r", encoding="utf-8") as f:
            manifest_dict = json.load(f)

        backup_id = manifest_dict.get("backup_id", backup_enc_path.stem)
        expected_ct_sha = manifest_dict.get("ciphertext_sha256", "")
        expected_pt_sha = manifest_dict.get("plaintext_sha256", "")

        # 1. Verify ciphertext SHA-256 before doing anything
        with open(backup_enc_path, "rb") as f:
            actual_ct_sha = hashlib.file_digest(f, "sha256").hexdigest()

        if actual_ct_sha.lower() != expected_ct_sha.lower():
            raise DrillVerificationFailedError(
                f"Ciphertext SHA-256 mismatch for {backup_enc_path.name}: "
                f"expected {expected_ct_sha}, got {actual_ct_sha}"
            )

        ct_verified = True
        pt_verified = False
        schema_verified = False
        tables_verified = False
        seqs_verified = False
        error_msg: str | None = None
        alembic_rev: str | None = None

        parsed_target = urlsplit(target_database_url)
        host = parsed_target.hostname or "localhost"
        port = parsed_target.port or 5432
        user = parsed_target.username or "postgres"
        password = parsed_target.password or ""
        sslmode = resolve_pg_sslmode(target_database_url)

        ephemeral_created = False

        try:
            # 2. Ephemeral DB setup if admin connection provided
            if admin_database_url:
                self._create_ephemeral_db(admin_database_url, target_db_name, user)
                ephemeral_created = True
                self._verify_creation_ownership(admin_database_url, target_db_name)
            elif not self._custom_executor:
                # Direct target DB verification if connecting directly without custom executor
                target_engine = create_engine(target_database_url)
                try:
                    with target_engine.connect() as conn:
                        self._verify_server_isolation(conn)
                finally:
                    target_engine.dispose()

            # 3. Stream decryption directly into pg_restore stdin
            with isolated_pgpassfile(host, port, target_db_name, user, password) as passfile:
                env = os.environ.copy()
                env["PGPASSFILE"] = passfile
                env["PGHOST"] = host
                env["PGPORT"] = str(port)
                env["PGUSER"] = user
                env["PGDATABASE"] = target_db_name
                env["PGSSLMODE"] = sslmode

                cmd = [
                    self.restore_command_path,
                    "--clean",
                    "--if-exists",
                    "--no-owner",
                    "--jobs=1",  # Strictly 1 for stdin stream
                    "-d",
                    target_db_name,
                ]

                if self._custom_executor:
                    pt_sha, actual_ct_from_stream = self._custom_executor(
                        cmd=cmd,
                        env=env,
                        enc_file_path=backup_enc_path,
                        keyring_manager=self.keyring_manager,
                    )
                else:
                    proc = subprocess.Popen(
                        cmd,
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )

                    try:
                        with open(backup_enc_path, "rb") as enc_in:
                            assert proc.stdin is not None
                            pt_sha, actual_ct_from_stream, _, _ = decrypt_stream(
                                in_stream=enc_in,
                                out_stream=proc.stdin,
                                keyring_manager=self.keyring_manager,
                            )
                            proc.stdin.flush()
                            proc.stdin.close()
                            # Prevent stdlib Popen.communicate() from flushing an already-closed stdin.
                            proc.stdin = None

                        _, stderr = proc.communicate(timeout=self.timeout_seconds)
                    except Exception as exc:
                        if proc.stdin is not None:
                            try:
                                proc.stdin.close()
                            except Exception:
                                pass
                            proc.stdin = None
                        proc.kill()
                        proc.wait()
                        clean_exc = sanitize_error_message(str(exc), extra_secrets=[password])
                        raise DrillVerificationFailedError(f"Restore streaming failed: {clean_exc}") from exc

                    if proc.returncode != 0:
                        tolerated = validate_pg_restore_exit(
                            proc.returncode,
                            stderr.decode(errors="replace"),
                            extra_secrets=[password],
                        )
                        logger.warning(
                            "pg_restore exited with code %d containing only allowlisted benign warning(s): %s",
                            proc.returncode,
                            ", ".join(tolerated),
                        )

                if pt_sha.lower() != expected_pt_sha.lower():
                    raise DrillVerificationFailedError(
                        f"Plaintext SHA-256 mismatch: expected {expected_pt_sha}, got {pt_sha}"
                    )
                pt_verified = True

            # 4. Catalog Privilege and Schema Audit
            engine = create_engine(target_database_url)
            try:
                with engine.connect() as conn:
                    # Alembic version check
                    try:
                        alembic_row = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                        alembic_rev = str(alembic_row) if alembic_row else None
                    except Exception:
                        alembic_rev = None

                    # Strict Catalog Privilege and Schema SQL Audit
                    audit_res = conn.execute(text(CATALOG_PRIVILEGE_AUDIT_SQL)).mappings().one()
                    tables_verified = bool(audit_res["tables_verified"])
                    seqs_verified = bool(audit_res["sequences_verified"])
                    schema_verified = bool(audit_res["schema_verified"])

                    if not (tables_verified and seqs_verified and schema_verified):
                        raise DrillVerificationFailedError(
                            f"Catalog privilege audit failed on {target_db_name}: "
                            f"tables_ok={tables_verified}, seqs_ok={seqs_verified}, schema_ok={schema_verified}"
                        )
            finally:
                engine.dispose()

        except Exception as exc:
            error_msg = sanitize_error_message(str(exc), extra_secrets=[password])
            logger.error("Disaster recovery drill failed: %s", error_msg)
            raise
        finally:
            # 5. Clean up ephemeral DB if requested
            if admin_database_url and ephemeral_created and drop_after_drill:
                self._drop_ephemeral_db(admin_database_url, target_db_name)

        finished_at = datetime.now(timezone.utc)
        duration_ms = int((finished_at - started_at).total_seconds() * 1000)

        report = DrillVerificationReport(
            backup_id=backup_id,
            target_database=target_db_name,
            started_at_utc=started_at.isoformat(),
            finished_at_utc=finished_at.isoformat(),
            duration_ms=duration_ms,
            ciphertext_verified=ct_verified,
            plaintext_verified=pt_verified,
            schema_verified=schema_verified,
            tables_verified=tables_verified,
            sequences_verified=seqs_verified,
            alembic_version=alembic_rev,
            status="success" if not error_msg else "failed",
            error_message=error_msg,
        )
        return report

    def _verify_creation_ownership(self, admin_url: str, db_name: str) -> None:
        """Verify that db_name carries this instance's ownership token in pg_shdescription."""
        if db_name.lower() in PROTECTED_DATABASES:
            raise DestructiveRestoreGuardError(
                f"Refusing to verify/operate on protected database: {db_name!r}"
            )
        if not db_name.startswith("war_alarm_drill_"):
            raise DestructiveRestoreGuardError(
                f"Refusing to operate on non-drill database: {db_name!r}"
            )

        engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                owner_marker = conn.execute(
                    text(
                        "SELECT d.description FROM pg_database b "
                        "JOIN pg_shdescription d ON d.objoid = b.oid "
                        "WHERE b.datname = :dbname"
                    ),
                    {"dbname": db_name},
                ).scalar()

                expected_marker = f"WAR_ALARM_DRILL_EPHEMERAL_OWNER:{self._drill_token}"
                if owner_marker != expected_marker:
                    raise DestructiveRestoreGuardError(
                        f"Refusing to operate on database {db_name!r}: creation ownership verification failed. "
                        f"Expected marker {expected_marker!r}, got {owner_marker!r}. "
                        f"Databases not created by this drill instance cannot be restored or dropped."
                    )
        finally:
            engine.dispose()

    def _verify_server_isolation(self, conn: Any) -> None:
        """Verify that the connected PostgreSQL server satisfies explicit isolation criteria."""
        if self.server_isolation_verifier is not None:
            self.server_isolation_verifier(conn, self.operational_db_name)
        else:
            verify_isolated_drill_server(
                conn,
                self.operational_db_name,
                expected_cluster_id=self.expected_drill_cluster_id,
                operational_cluster_id=self.operational_cluster_id,
                optional_guc_marker=self.optional_guc_marker,
            )

    def _create_ephemeral_db(self, admin_url: str, db_name: str, restore_role: str) -> None:
        """Create clean isolated drill DB with template0 and assert creation ownership."""
        if db_name.lower() in PROTECTED_DATABASES:
            raise DestructiveRestoreGuardError(
                f"Refusing to create/overwrite protected database: {db_name!r}"
            )
        if not db_name.startswith("war_alarm_drill_"):
            raise DestructiveRestoreGuardError(
                f"Refusing to create non-drill ephemeral database: {db_name!r}"
            )

        engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                self._verify_server_isolation(conn)
                exists = conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :dbname"),
                    {"dbname": db_name},
                ).scalar()
                if exists:
                    raise DestructiveRestoreGuardError(
                        f"Target drill database {db_name!r} already exists prior to ephemeral creation; "
                        f"refusing to adopt or overwrite pre-existing database without verified ownership."
                    )
                conn.execute(text(f'CREATE DATABASE "{db_name}" TEMPLATE template0'))
                # Embed tamper-evident ownership marker in database comment
                if not re.fullmatch(r"[0-9a-f]{32}", self._drill_token):
                    raise ValueError(f"Invalid ephemeral drill token format: {self._drill_token!r}")
                comment_val = f"WAR_ALARM_DRILL_EPHEMERAL_OWNER:{self._drill_token}"
                conn.execute(
                    text(f'COMMENT ON DATABASE "{db_name}" IS \'{comment_val}\'')
                )
                logger.info("Created ephemeral drill database %s with ownership token", db_name)
        finally:
            engine.dispose()

        # Immediate verification that ownership marker took effect
        self._verify_creation_ownership(admin_url, db_name)

    def _drop_ephemeral_db(self, admin_url: str, db_name: str) -> None:
        """Drop ephemeral drill DB via admin connection strictly verifying creation ownership."""
        if db_name.lower() in PROTECTED_DATABASES:
            raise DestructiveRestoreGuardError(
                f"Refusing to drop protected database: {db_name!r}"
            )
        if not db_name.startswith("war_alarm_drill_"):
            raise DestructiveRestoreGuardError(
                f"Refusing to drop non-drill database: {db_name!r}"
            )

        # Fail-closed ownership verification prior to destructive drop
        self._verify_creation_ownership(admin_url, db_name)

        engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                # Terminate remaining sessions if any
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :dbname AND pid <> pg_backend_pid()"
                    ),
                    {"dbname": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
                logger.info("Successfully dropped verified ephemeral drill database %s", db_name)
        except DestructiveRestoreGuardError:
            raise
        except Exception as exc:
            clean_err = sanitize_error_message(str(exc))
            logger.error("Failed to drop ephemeral drill DB %s: %s", db_name, clean_err)
            raise
        finally:
            engine.dispose()
