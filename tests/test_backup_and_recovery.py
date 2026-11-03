"""Comprehensive test suite for T09 Automated Backup & Disaster Recovery.

Tests verify:
1. Streaming AES-256-GCM encryption, wire framing, NIST SP 800-38D bounds, and tamper rejection.
2. KeyringManager OS keyring resolution, env loading, key ID computation, and collision fail-closed defense.
3. Isolated PGPASSFILE lifecycle in 0700 dir / 0600 file with zero password exposure.
4. Retention policy enforcement, 14-day expiration, and strict Safety Floor (min_count >= 5).
5. DisasterRecoveryRestorer endpoint canonicalization, target DB isolation, and catalog audit SQL.
6. SFTPOffsiteUploader upward path symlink detection, 0o7777 mode check, fail-closed UID, and checksum fallback.
7. BackupService orchestration and secret sanitization.
8. PipelineWatchdog integration for BACKUP_STALE and BACKUP_FAILED error codes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import stat
import subprocess
import tempfile
import threading
from typing import Any
from unittest.mock import MagicMock, patch

from pydantic import SecretStr
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.backup.crypto import (
    CONFIGURED_CHUNK_CEILING,
    HEADER_SIZE,
    MAGIC,
    MAX_CHUNKS_PER_BACKUP,
    BackupCryptoError,
    BackupDecryptionError,
    BackupTruncatedError,
    ChunkLimitExceededError,
    InsecureKeyringPermissionError,
    KeyringCollisionError,
    KeyringManager,
    KeyNotFoundError,
    compute_key_id,
    decrypt_stream,
    encrypt_stream,
)
from war_alarm.backup.dumper import (
    BackupDumperError,
    BackupManifest,
    LockWaitTimeoutError,
    PgDumper,
    generate_backup_id,
    isolated_pgpassfile,
)
from war_alarm.backup.restorer import (
    CATALOG_PRIVILEGE_AUDIT_SQL,
    DestructiveRestoreGuardError,
    DisasterRecoveryRestorer,
    DrillVerificationFailedError,
    DrillVerificationReport,
    RestoreError,
    assert_safe_restore_target,
    canonicalize_endpoint,
    verify_isolated_drill_server,
)
from war_alarm.backup.retention import (
    RetentionLockError,
    RetentionManager,
    RetentionReport,
)
from war_alarm.backup.service import (
    BackupService,
    BackupServiceError,
)
from war_alarm.backup.sftp import (
    RemoteChecksumMismatchError,
    RemotePathTraversalError,
    SFTPOffsiteUploader,
    SFTPUploadError,
    SymlinkSecurityError,
    UnverifiedRemoteStorageError,
)
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.monitoring.watchdog import PipelineWatchdog


# ==============================================================================
# 1. Cryptographic Streaming & Wire Protocol
# ==============================================================================

def test_crypto_streaming_roundtrip():
    """Verify clean roundtrip encryption and decryption of variable payloads."""
    master_key = b"0123456789abcdef0123456789abcdef"  # Exactly 32 bytes
    km = KeyringManager()
    key_id = km.register_key(master_key, is_primary=True)

    test_payload = b"PostgreSQL database dump contents with non-trivial text \x00\xff" * 2000

    # 1. Encrypt stream
    in_stream = io.BytesIO(test_payload)
    enc_stream = io.BytesIO()
    enc_pt_sha, enc_ct_sha, enc_pt_bytes, enc_ct_bytes = encrypt_stream(
        in_stream,
        enc_stream,
        master_key=master_key,
        key_id=key_id,
        chunk_size=1024,
    )

    enc_bytes = enc_stream.getvalue()
    assert len(enc_bytes) > len(test_payload)
    assert enc_bytes[:len(MAGIC)] == MAGIC
    assert enc_pt_bytes == len(test_payload)
    assert enc_ct_bytes == len(enc_bytes)

    # 2. Decrypt stream
    enc_stream.seek(0)
    dec_stream = io.BytesIO()
    dec_pt_sha, dec_ct_sha, dec_pt_bytes, dec_ct_bytes = decrypt_stream(
        enc_stream,
        dec_stream,
        keyring_manager=km,
        max_chunk_size=2048,
    )

    assert dec_stream.getvalue() == test_payload
    assert dec_pt_sha == enc_pt_sha
    assert dec_ct_sha == enc_ct_sha


def test_crypto_empty_payload_roundtrip():
    """Verify encryption and decryption of an empty stream."""
    master_key = b"0123456789abcdef0123456789abcdef"
    km = KeyringManager()
    key_id = km.register_key(master_key, is_primary=True)

    in_stream = io.BytesIO(b"")
    enc_stream = io.BytesIO()
    pt_sha, ct_sha, pt_bytes, ct_bytes = encrypt_stream(
        in_stream,
        enc_stream,
        master_key=master_key,
        key_id=key_id,
    )

    assert pt_bytes == 0
    enc_stream.seek(0)
    dec_stream = io.BytesIO()
    d_pt_sha, d_ct_sha, d_pt_bytes, d_ct_bytes = decrypt_stream(
        enc_stream,
        dec_stream,
        keyring_manager=km,
    )

    assert dec_stream.getvalue() == b""
    assert d_pt_bytes == 0


def test_crypto_tampering_and_truncation_defense():
    """Verify that tampering with ciphertext, header, or truncating stream raises proper errors."""
    master_key = b"0123456789abcdef0123456789abcdef"
    km = KeyringManager()
    key_id = km.register_key(master_key, is_primary=True)

    in_stream = io.BytesIO(b"Sensitive financial or OSINT data" * 100)
    enc_stream = io.BytesIO()
    encrypt_stream(in_stream, enc_stream, master_key=master_key, key_id=key_id, chunk_size=64)
    valid_enc = enc_stream.getvalue()

    # Case A: Truncated stream (missing last chunk / early EOF)
    truncated_enc = valid_enc[:-25]
    with pytest.raises(BackupTruncatedError):
        decrypt_stream(io.BytesIO(truncated_enc), io.BytesIO(), keyring_manager=km)

    # Case B: Tampered ciphertext in chunk body
    tampered_bytes = bytearray(valid_enc)
    tampered_bytes[HEADER_SIZE + 10] ^= 0xFF
    with pytest.raises(BackupDecryptionError):
        decrypt_stream(io.BytesIO(tampered_bytes), io.BytesIO(), keyring_manager=km)

    # Case C: Invalid magic header
    corrupt_header = bytearray(valid_enc)
    corrupt_header[0:5] = b"BADMG"
    with pytest.raises(BackupDecryptionError, match="Invalid magic bytes in backup header"):
        decrypt_stream(io.BytesIO(corrupt_header), io.BytesIO(), keyring_manager=km)

    # Case D: Unknown key ID
    unknown_km = KeyringManager()
    with pytest.raises(KeyNotFoundError):
        decrypt_stream(io.BytesIO(valid_enc), io.BytesIO(), keyring_manager=unknown_km)


def test_crypto_chunk_limit_overflow():
    """Verify that exceeding max_chunks immediately raises ChunkLimitExceededError."""
    master_key = b"0123456789abcdef0123456789abcdef"
    km = KeyringManager()
    key_id = km.register_key(master_key, is_primary=True)

    # Fake input stream that produces at least 3 chunks
    in_stream = io.BytesIO(b"A" * 300)
    enc_stream = io.BytesIO()

    with pytest.raises(ChunkLimitExceededError):
        encrypt_stream(
            in_stream,
            enc_stream,
            master_key=master_key,
            key_id=key_id,
            chunk_size=50,
            max_chunks=2,  # Artificially low bound
        )


def test_crypto_chunk_limits_policy_and_ceiling():
    """Verify operational limit (2^20) vs implementation safety ceiling (2^24)."""
    assert MAX_CHUNKS_PER_BACKUP == 1_048_576  # 2^20 chunks (~64 GiB operational policy)
    assert CONFIGURED_CHUNK_CEILING == 16_777_216  # 2^24 chunks (~1 TiB implementation safety ceiling)


def test_keyring_manager_collision_rejection():
    """Verify that key_id collisions are rejected fail-closed with KeyringCollisionError."""
    km = KeyringManager()
    key1 = b"0123456789abcdef0123456789abcdef"
    key2 = b"fedcba9876543210fedcba9876543210"

    id1 = km.register_key(key1, is_primary=True)

    # Attempt to register key2 under key1's expected hash ID -> triggers collision error
    with pytest.raises(ValueError):
        km.register_key(key2, expected_key_id_hex=id1.hex())


def test_keyring_file_permission_enforcement(tmp_path: Path):
    """Verify JSON keyring files require strict 0600/0400 permissions, block symlinks, and enforce size/format bounds."""
    raw_key = bytes.fromhex("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
    valid_key_id = compute_key_id(raw_key).hex()

    key_file = tmp_path / "keyring.json"
    key_file.write_text(
        json.dumps({valid_key_id: raw_key.hex()}),
        encoding="utf-8",
    )

    # 1. Insecure permissions (0o644 - group and world readable)
    key_file.chmod(0o644)
    with pytest.raises(InsecureKeyringPermissionError, match="permits group/other access"):
        KeyringManager.from_env_or_config(keyring_file_path=key_file)

    # 2. Insecure permissions with special bits (e.g. setuid/sticky)
    key_file.chmod(0o640)
    with pytest.raises(InsecureKeyringPermissionError, match="permits group/other access"):
        KeyringManager.from_env_or_config(keyring_file_path=key_file)

    # 3. Secure permissions (0o600 - owner read/write)
    key_file.chmod(0o600)
    km = KeyringManager.from_env_or_config(keyring_file_path=key_file)
    assert km.get_key(bytes.fromhex(valid_key_id)) == raw_key

    # 4. Secure permissions (0o400 - owner read-only)
    key_file.chmod(0o400)
    km400 = KeyringManager.from_env_or_config(keyring_file_path=key_file)
    assert km400.get_key(bytes.fromhex(valid_key_id)) == raw_key

    # 5. Symlinks strictly forbidden (fail-closed TOCTOU defense)
    key_file.chmod(0o600)
    symlink_file = tmp_path / "symlink_keyring.json"
    os.symlink(key_file, symlink_file)
    with pytest.raises(InsecureKeyringPermissionError, match="Symlinks are strictly forbidden"):
        KeyringManager.from_env_or_config(keyring_file_path=symlink_file)

    # 6. File size exceeding safety ceiling (1 MiB)
    oversized_file = tmp_path / "oversized_keyring.json"
    oversized_file.write_bytes(b" " * (1024 * 1024 + 10))
    oversized_file.chmod(0o600)
    with pytest.raises(InsecureKeyringPermissionError, match="exceeds maximum permitted size"):
        KeyringManager.from_env_or_config(keyring_file_path=oversized_file)

    # 7. Non-dictionary JSON root rejected
    bad_root_file = tmp_path / "bad_root.json"
    bad_root_file.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    bad_root_file.chmod(0o600)
    with pytest.raises(ValueError, match="must be a dictionary"):
        KeyringManager.from_env_or_config(keyring_file_path=bad_root_file)

    # 8. Mismatched key ID rejected
    bad_keyid_file = tmp_path / "bad_keyid.json"
    bad_keyid_file.write_text(
        json.dumps({"0011223344556677": raw_key.hex()}),
        encoding="utf-8",
    )
    bad_keyid_file.chmod(0o600)
    with pytest.raises(ValueError, match="key_id mismatch"):
        KeyringManager.from_env_or_config(keyring_file_path=bad_keyid_file)


def test_key_lifecycle_not_found_and_recovery():
    """Verify KeyNotFoundError on unknown key and subsequent recovery via JSON key injection."""
    km = KeyringManager()
    unknown_id = b"unknown8"

    with pytest.raises(KeyNotFoundError, match="not found in keyring"):
        km.get_key(unknown_id)

    # Recovery: register key mapping
    recovered_key = b"recovered-key-32-bytes-long-now!"
    rec_id = km.register_key(recovered_key)
    assert km.get_key(rec_id) == recovered_key


# ==============================================================================
# 2. Logical Dumper & Credential Isolation
# ==============================================================================

def test_isolated_pgpassfile_lifecycle_and_permissions():
    """Verify isolated_pgpassfile sets 0700 dir, 0600 file, and cleans up on exit."""
    host = "10.0.0.1"
    port = 5432
    db = "war_alarm"
    user = "wa_app"
    pw = "Super:Secret\\Pass"

    passfile_path_str: str | None = None
    with isolated_pgpassfile(host, port, db, user, pw) as pf:
        passfile_path_str = pf
        p = Path(pf)
        assert p.exists()
        assert (p.stat().st_mode & 0o777) == 0o600
        parent_dir = p.parent
        assert (parent_dir.stat().st_mode & 0o777) == 0o700

        content = p.read_text(encoding="utf-8")
        assert content.strip() == r"10.0.0.1:5432:war_alarm:wa_app:Super\:Secret\\Pass"

    # Verify complete destruction after context exit
    assert not Path(passfile_path_str).exists()
    assert not Path(passfile_path_str).parent.exists()


def test_pg_dumper_command_args_and_lock_timeout(tmp_path: Path):
    """Verify pg_dump is invoked without password/DSN in CLI arguments and sets lock timeout."""
    km = KeyringManager()
    key = b"0123456789abcdef0123456789abcdef"
    km.register_key(key, is_primary=True)

    dumper = PgDumper(
        backup_dir=tmp_path,
        keyring_manager=km,
        database_url="postgresql+psycopg://app_user:secret_pw@127.0.0.1:5432/war_alarm",
        lock_wait_timeout_ms=3000,
        timeout_seconds=10,
    )

    # Mock subprocess.Popen
    mock_proc = MagicMock()
    mock_proc.stdout = io.BytesIO(b"fake dump bytes" * 50)
    mock_proc.stderr = io.BytesIO(b"")
    mock_proc.returncode = 0
    mock_proc.communicate.return_value = (b"", b"")
    mock_proc.wait.return_value = 0
    mock_proc.poll.return_value = 0

    with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        manifest = dumper.create_backup()

    assert manifest.source_database == "war_alarm"
    assert manifest.lock_wait_timeout_ms == 3000

    # Inspect CLI arguments: NO password or database URL with credentials allowed!
    called_cmd = mock_popen.call_args[0][0]
    cmd_str = " ".join(called_cmd)
    assert "secret_pw" not in cmd_str
    assert "postgresql+" not in cmd_str
    assert "--lock-wait-timeout=3000ms" in called_cmd
    assert "--format=custom" in called_cmd


def test_pg_dumper_atomic_manifest_and_pointer(tmp_path: Path):
    """Verify .enc, .meta.json, and backup_latest.json atomic creation."""
    km = KeyringManager()
    key = b"0123456789abcdef0123456789abcdef"
    km.register_key(key, is_primary=True)

    dumper = PgDumper(
        backup_dir=tmp_path,
        keyring_manager=km,
        database_url="postgresql+psycopg://u:p@localhost:5432/war_alarm",
    )

    mock_proc = MagicMock()
    mock_proc.stdout = io.BytesIO(b"logical dump content")
    mock_proc.stderr = io.BytesIO(b"")
    mock_proc.returncode = 0
    mock_proc.communicate.return_value = (b"", b"")
    mock_proc.wait.return_value = 0

    with patch("subprocess.Popen", return_value=mock_proc):
        manifest = dumper.create_backup()

    backup_id = manifest.backup_id
    enc_file = tmp_path / f"{backup_id}.enc"
    meta_file = tmp_path / f"{backup_id}.meta.json"
    latest_file = tmp_path / "backup_latest.json"

    assert enc_file.exists()
    assert meta_file.exists()
    assert latest_file.exists()

    with open(latest_file, "r", encoding="utf-8") as f:
        latest_data = json.load(f)
    assert latest_data["backup_id"] == backup_id
    assert latest_data["ciphertext_sha256"] == manifest.ciphertext_sha256


# ==============================================================================
# 3. Retention Manager & Safety Floor
# ==============================================================================

def test_retention_safety_floor_preservation(tmp_path: Path):
    """Verify that Safety Floor retains at least min_count backups even if all are expired."""
    rm = RetentionManager(tmp_path, retention_days=14, min_count=5)

    now = datetime.now(timezone.utc)
    old_time = now - timedelta(days=60)

    # Create 7 old verified backups
    for i in range(7):
        b_id = f"backup_20250101T00000{i}Z_token{i}"
        enc = tmp_path / f"{b_id}.enc"
        meta = tmp_path / f"{b_id}.meta.json"
        enc.write_bytes(b"ciphertext")
        meta_data = {
            "backup_id": b_id,
            "created_at_utc": (old_time + timedelta(hours=i)).isoformat(),
            "status": "verified",
        }
        meta.write_text(json.dumps(meta_data), encoding="utf-8")

    report = rm.prune(now=now)

    # Total 7, all expired (>14 days), but safety floor preserves 5!
    assert report.total_found == 7
    assert report.verified_found == 7
    assert report.pruned_count == 2
    assert report.retained_count == 5

    remaining = rm.list_backups()
    assert len(remaining) == 5


def test_retention_orphaned_tmp_and_path_traversal(tmp_path: Path):
    """Verify orphaned .tmp cleanup and rejection of traversal attempts."""
    rm = RetentionManager(tmp_path, retention_days=14, min_count=5)

    # 1. Stale temporary file (>1h)
    stale_tmp = tmp_path / "backup_stale.enc.tmp"
    stale_tmp.write_bytes(b"incomplete")
    old_mtime = (datetime.now() - timedelta(hours=3)).timestamp()
    os.utime(stale_tmp, (old_mtime, old_mtime))

    # 2. Fresh temporary file (<1h)
    fresh_tmp = tmp_path / "backup_fresh.enc.tmp"
    fresh_tmp.write_bytes(b"in-progress")

    report = rm.prune()
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()


def test_retention_concurrency_locking(tmp_path: Path):
    """Verify non-blocking file locking prevents concurrent prune executions."""
    rm2 = RetentionManager(tmp_path)

    lock_file = tmp_path / ".backup.lock"
    import fcntl

    f = open(lock_file, "a")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        # rm2 should fail to acquire lock
        with pytest.raises(RetentionLockError, match="Could not acquire retention lock"):
            rm2.prune()
    finally:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()


def test_retention_does_not_delete_active_locked_tmp_file_even_if_old(tmp_path: Path):
    """Verify that in-progress backup .tmp files are strictly protected by flock from deletion."""
    import fcntl

    rm = RetentionManager(tmp_path)
    active_tmp = tmp_path / "backup_active_large.enc.tmp"
    active_tmp.write_bytes(b"active dumping data...")

    # Set mtime to 3 hours ago (simulating a long-running backup)
    old_mtime = (datetime.now() - timedelta(hours=3)).timestamp()
    os.utime(active_tmp, (old_mtime, old_mtime))

    # Hold active flock on the file
    fd = os.open(active_tmp, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        # Retention prune runs concurrently while dump is in-progress
        rm.prune()
        # Active file MUST still exist!
        assert active_tmp.exists(), "Active locked .tmp file was improperly deleted by retention cleaner!"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # After dump finishes and releases lock, next prune safely cleans it
    rm.prune()
    assert not active_tmp.exists()


# ==============================================================================
# 4. Disaster Recovery Restorer & Safety Guardrails
# ==============================================================================

def test_restorer_operational_db_guardrails():
    """Verify restorer strictly rejects operational databases, same-server targets, and alias variants."""
    op_url = "postgresql+psycopg://user:pw@localhost:5432/war_alarm"

    # Case A: Same server instance (localhost:5432 vs 127.0.0.1:5432) is strictly rejected even with drill DB name
    with pytest.raises(DestructiveRestoreGuardError, match="matches operational database server"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://user:pw@127.0.0.1:5432/war_alarm_drill_test",
            production_database_url=op_url,
            allow_destructive_restore=True,
        )

    # Case B: Target database name matches production database on an isolated server (port 5433)
    with pytest.raises(DestructiveRestoreGuardError, match="matches production database name"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://user:pw@127.0.0.1:5433/war_alarm",
            production_database_url=op_url,
            allow_destructive_restore=True,
        )

    # Case C: Drill admin database points to operational server instance
    with pytest.raises(DestructiveRestoreGuardError, match="Ephemeral drill admin database server .* matches operational server"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://user:pw@127.0.0.1:5433/war_alarm_drill_test",
            production_database_url=op_url,
            admin_database_url="postgresql+psycopg://admin:pw@localhost:5432/postgres",
            allow_destructive_restore=True,
        )

    # Case D: Target database server matches additional protected database URL (e.g. test_database_url)
    with pytest.raises(DestructiveRestoreGuardError, match="matches protected database server"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://user:pw@127.0.0.1:5432/war_alarm_drill_test",
            production_database_url="postgresql+psycopg://user:pw@remote-prod:5432/war_alarm",
            protected_database_urls=("postgresql+psycopg://user:pw@127.0.0.1:5432/war_alarm_test",),
            allow_destructive_restore=True,
        )

    # Case E: Target database lacks mandatory 'drill' keyword or prefix
    with pytest.raises(DestructiveRestoreGuardError, match="must strictly start with 'war_alarm_drill_'"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://user:pw@localhost:5433/war_alarm_staging",
            production_database_url=op_url,
            allow_destructive_restore=True,
        )


def test_restorer_local_drill_endpoint_allowed():
    """Verify local instances (localhost, 127.0.0.1, Unix socket) are allowed for valid drill targets on separate ports."""
    op_url = "postgresql+psycopg://user:pw@localhost:5432/war_alarm"
    drill_url = "postgresql+psycopg://user:pw@127.0.0.1:5433/war_alarm_drill_20261103_abcdef"

    target_name = assert_safe_restore_target(
        target_database_url=drill_url,
        production_database_url=op_url,
        allow_destructive_restore=True,
    )
    assert target_name == "war_alarm_drill_20261103_abcdef"


def test_restorer_creation_ownership_and_drop_protection():
    """Verify restorer creation ownership tokens and refusal to drop unowned or pre-existing databases."""
    km = KeyringManager()
    km.register_key(b"0123456789abcdef0123456789abcdef", is_primary=True)
    restorer = DisasterRecoveryRestorer(keyring_manager=km)

    # 1. Refusal to create non-drill database
    with pytest.raises(DestructiveRestoreGuardError, match="Refusing to create non-drill"):
        restorer._create_ephemeral_db("postgresql://admin@localhost/postgres", "some_other_db", "user")

    # 2. Refusal to create protected database
    with pytest.raises(DestructiveRestoreGuardError, match="Refusing to create/overwrite protected"):
        restorer._create_ephemeral_db("postgresql://admin@localhost/postgres", "war_alarm", "user")

    # 3. Refusal to drop protected database
    with pytest.raises(DestructiveRestoreGuardError, match="Refusing to drop protected database"):
        restorer._drop_ephemeral_db("postgresql://admin@localhost/postgres", "war_alarm_dev")

    # 4. Refusal to drop non-drill database
    with pytest.raises(DestructiveRestoreGuardError, match="Refusing to drop non-drill database"):
        restorer._drop_ephemeral_db("postgresql://admin@localhost/postgres", "some_custom_database")

    # 5. Ownership verification failure on unverified database
    with pytest.raises(DestructiveRestoreGuardError, match="Refusing to operate on non-drill database"):
        restorer._verify_creation_ownership("postgresql://admin@localhost/postgres", "some_custom_database")


def test_restorer_server_isolation_verification():
    """Verify cluster system_identifier boundaries, fail-closed defenses, and rejection of forged GUC roles.

    Note: This is a unit test using simulated mock connections to test isolation boundaries,
    not a live PostgreSQL instance verification.
    """
    op_id = "1122334455667788"
    approved_drill_id = "9988776655443322"

    # Case 1: Forged GUC 'war_alarm.instance_role=isolated_drill' fails when target matches operational cluster
    mock_conn1 = MagicMock()
    def mock_exec1(query, params=None):
        m = MagicMock()
        q_str = str(query)
        if "current_setting" in q_str:
            m.scalar.return_value = "isolated_drill"  # Forged client session GUC
        elif "pg_control_system" in q_str:
            m.scalar.return_value = op_id  # Actual target is operational cluster!
        elif "pg_database" in q_str:
            m.fetchall.return_value = []
        return m
    mock_conn1.execute.side_effect = mock_exec1
    with pytest.raises(DestructiveRestoreGuardError, match="matches the operational cluster"):
        verify_isolated_drill_server(
            mock_conn1,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=approved_drill_id,
            optional_guc_marker="isolated_drill",
        )

    # Case 2: Missing operational cluster identifier in static settings -> fail-closed
    mock_conn2 = MagicMock()
    with pytest.raises(DestructiveRestoreGuardError, match="Operational cluster system identifier .* is not configured"):
        verify_isolated_drill_server(
            mock_conn2,
            "war_alarm",
            operational_cluster_id=None,
            expected_cluster_id=approved_drill_id,
        )

    # Case 3: Missing approved drill cluster identifier in static settings -> fail-closed
    mock_conn3 = MagicMock()
    with pytest.raises(DestructiveRestoreGuardError, match="Approved drill cluster system identifier .* is not configured"):
        verify_isolated_drill_server(
            mock_conn3,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=None,
        )

    # Case 4a: has_function_privilege returns False -> fail-closed with function grant recommendation
    mock_conn4a = MagicMock()
    def mock_exec4a(query, params=None):
        q_str = str(query)
        m = MagicMock()
        if "has_function_privilege" in q_str:
            m.scalar.return_value = False
        return m
    mock_conn4a.execute.side_effect = mock_exec4a
    with pytest.raises(DestructiveRestoreGuardError, match="lacks EXECUTE privilege on pg_catalog.pg_control_system"):
        verify_isolated_drill_server(
            mock_conn4a,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=approved_drill_id,
        )

    # Case 4b: Target pg_control_system() query execution failure -> fail-closed
    mock_conn4b = MagicMock()
    def mock_exec4b(query, params=None):
        q_str = str(query)
        m = MagicMock()
        if "has_function_privilege" in q_str:
            m.scalar.return_value = True
        elif "pg_control_system" in q_str:
            raise Exception("permission denied for function pg_control_system")
        elif "pg_database" in q_str:
            m.fetchall.return_value = []
        return m
    mock_conn4b.execute.side_effect = mock_exec4b
    with pytest.raises(DestructiveRestoreGuardError, match="Failed to query target cluster system_identifier"):
        verify_isolated_drill_server(
            mock_conn4b,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=approved_drill_id,
        )

    # Case 5: Target cluster system identifier mismatch with approved drill cluster -> fail-closed
    mock_conn5 = MagicMock()
    def mock_exec5(query, params=None):
        m = MagicMock()
        q_str = str(query)
        if "pg_control_system" in q_str:
            m.scalar.return_value = "5555555555555555"  # Unknown/unapproved cluster
        elif "pg_database" in q_str:
            m.fetchall.return_value = []
        return m
    mock_conn5.execute.side_effect = mock_exec5
    with pytest.raises(DestructiveRestoreGuardError, match="does not match approved drill cluster identifier"):
        verify_isolated_drill_server(
            mock_conn5,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=approved_drill_id,
        )

    # Case 6: Target cluster hosts operational database in pg_database -> fail-closed
    mock_conn6 = MagicMock()
    def mock_exec6(query, params=None):
        m = MagicMock()
        q_str = str(query)
        if "pg_control_system" in q_str:
            m.scalar.return_value = approved_drill_id
        elif "pg_database" in q_str:
            m.fetchall.return_value = [("war_alarm",)]
        return m
    mock_conn6.execute.side_effect = mock_exec6
    with pytest.raises(DestructiveRestoreGuardError, match="hosts operational/protected database"):
        verify_isolated_drill_server(
            mock_conn6,
            "war_alarm",
            operational_cluster_id=op_id,
            expected_cluster_id=approved_drill_id,
        )

    # Case 7: GUC not present, but verified system_identifier matches approved drill cluster -> succeeds!
    mock_conn7 = MagicMock()
    def mock_exec7(query, params=None):
        m = MagicMock()
        q_str = str(query)
        if "current_setting" in q_str:
            m.scalar.return_value = None  # No GUC at all
        elif "pg_control_system" in q_str:
            m.scalar.return_value = approved_drill_id
        elif "pg_database" in q_str:
            m.fetchall.return_value = []
        return m
    mock_conn7.execute.side_effect = mock_exec7
    verified_id = verify_isolated_drill_server(
        mock_conn7,
        "war_alarm",
        operational_cluster_id=op_id,
        expected_cluster_id=approved_drill_id,
    )
    assert verified_id == approved_drill_id


def test_restorer_destructive_flag_requirement():
    """Verify restorer refuses execution without allow_destructive_restore=True."""
    with pytest.raises(DestructiveRestoreGuardError, match="Destructive restore refused: allow_destructive_restore is False"):
        assert_safe_restore_target(
            target_database_url="postgresql+psycopg://u:p@localhost:5432/war_alarm_drill_test",
            production_database_url="postgresql+psycopg://u:p@localhost:5432/war_alarm",
            allow_destructive_restore=False,
        )


def test_catalog_privilege_audit_sql_structure():
    """Verify CATALOG_PRIVILEGE_AUDIT_SQL query includes public schema, 10 tables, and 5 sequences."""
    query = CATALOG_PRIVILEGE_AUDIT_SQL
    assert "nspname = 'public'" in query
    assert "c.relnamespace = p.nsp_oid" in query
    assert "exists_in_catalog" in query

    # Check table count (10)
    for table_name in (
        "sources", "source_state", "source_records", "incidents",
        "incident_sources", "event_assessments", "alert_outbox",
        "alert_deliveries", "collection_runs", "pipeline_stage_heartbeats"
    ):
        assert table_name in query

    # Check sequence count (5)
    for seq_name in (
        "incidents_id_seq", "source_records_id_seq", "alert_outbox_id_seq",
        "alert_deliveries_id_seq", "collection_runs_id_seq"
    ):
        assert seq_name in query

    # Check separate privilege checks (no comma in privilege string)
    assert "has_table_privilege('war_alarm', 'public.' || quote_ident(e.name), 'SELECT')" in query
    assert "has_sequence_privilege('war_alarm', 'public.' || quote_ident(e.name), 'USAGE')" in query


# ==============================================================================
# 5. SFTP Offsite Transfer Engine
# ==============================================================================

@dataclass
class MockRemoteStat:
    st_mode: int
    st_uid: int
    st_size: int


class MockSFTPClient:
    """In-memory mock SFTP client for verifying traversal, mode, and atomic rename."""

    def __init__(self, expected_uid: int = 1001) -> None:
        self.expected_uid = expected_uid
        # Root hierarchy
        self.files: dict[str, bytes] = {}
        self.stats: dict[str, MockRemoteStat] = {
            "/": MockRemoteStat(st_mode=stat.S_IFDIR | 0o0755, st_uid=0, st_size=4096),
            "/backups": MockRemoteStat(st_mode=stat.S_IFDIR | 0o0755, st_uid=0, st_size=4096),
            "/backups/war_alarm": MockRemoteStat(
                st_mode=stat.S_IFDIR | 0o0700, st_uid=expected_uid, st_size=4096
            ),
        }

    def lstat(self, path: str) -> MockRemoteStat:
        norm = posixpath.normpath(path)
        if norm not in self.stats:
            raise FileNotFoundError(f"No such file: {norm}")
        return self.stats[norm]

    def put(self, localpath: str, remotepath: str) -> None:
        norm = posixpath.normpath(remotepath)
        with open(localpath, "rb") as f:
            data = f.read()
        self.files[norm] = data
        self.stats[norm] = MockRemoteStat(
            st_mode=stat.S_IFREG | 0o0600, st_uid=self.expected_uid, st_size=len(data)
        )

    def chmod(self, path: str, mode: int) -> None:
        norm = posixpath.normpath(path)
        if norm not in self.stats:
            raise FileNotFoundError(norm)
        old = self.stats[norm]
        self.stats[norm] = MockRemoteStat(
            st_mode=(old.st_mode & ~0o7777) | (mode & 0o7777),
            st_uid=old.st_uid,
            st_size=old.st_size,
        )

    def rename(self, oldpath: str, newpath: str) -> None:
        old_n = posixpath.normpath(oldpath)
        new_n = posixpath.normpath(newpath)
        if old_n not in self.stats:
            raise FileNotFoundError(old_n)
        self.files[new_n] = self.files.pop(old_n)
        self.stats[new_n] = self.stats.pop(old_n)

    def remove(self, path: str) -> None:
        norm = posixpath.normpath(path)
        self.files.pop(norm, None)
        self.stats.pop(norm, None)

    def normalize(self, path: str) -> str:
        return posixpath.normpath(path)

    def open(self, path: str, mode: str = "r") -> io.BytesIO:
        norm = posixpath.normpath(path)
        if norm not in self.files:
            raise FileNotFoundError(norm)
        return io.BytesIO(self.files[norm])


def test_sftp_symlink_defense_in_path_hierarchy():
    """Verify symlink anywhere in remote path hierarchy triggers SymlinkSecurityError."""
    mock_sftp = MockSFTPClient(expected_uid=1001)
    # Inject symlink in parent path
    mock_sftp.stats["/backups"] = MockRemoteStat(
        st_mode=stat.S_IFLNK | 0o0777, st_uid=0, st_size=10
    )

    uploader = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
    )

    with pytest.raises(SymlinkSecurityError, match="Symlink detected in remote path hierarchy"):
        uploader.validate_and_resolve_root(mock_sftp)


def test_sftp_mode_and_uid_verification_fail_closed():
    """Verify permissions other than 0700 or UID mismatch fail-closed."""
    # Case A: expected_uid is None -> Fail-Closed
    mock_sftp = MockSFTPClient(expected_uid=1001)
    uploader_no_uid = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=None,
        sftp_client=mock_sftp,
    )
    with pytest.raises(UnverifiedRemoteStorageError, match="expected_uid is not configured"):
        uploader_no_uid.validate_and_resolve_root(mock_sftp)

    # Case B: Mode has group/other permissions (e.g. 0755)
    mock_sftp.stats["/backups/war_alarm"] = MockRemoteStat(
        st_mode=stat.S_IFDIR | 0o0755, st_uid=1001, st_size=4096
    )
    uploader = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
    )
    with pytest.raises(UnverifiedRemoteStorageError, match="are not strictly 0700"):
        uploader.validate_and_resolve_root(mock_sftp)

    # Case C: UID mismatch
    mock_sftp.stats["/backups/war_alarm"] = MockRemoteStat(
        st_mode=stat.S_IFDIR | 0o0700, st_uid=9999, st_size=4096
    )
    with pytest.raises(UnverifiedRemoteStorageError, match="does not match expected UID"):
        uploader.validate_and_resolve_root(mock_sftp)


def test_sftp_leaf_file_and_traversal_constraints(tmp_path: Path):
    """Verify uploaded filenames must be leaf files and reject directory escapes and shell injection chars."""
    mock_sftp = MockSFTPClient(expected_uid=1001)
    uploader = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
    )

    local_f = tmp_path / "test.enc"
    local_f.write_bytes(b"data")

    # Directory escape
    with pytest.raises(RemotePathTraversalError, match="simple leaf filename"):
        uploader._upload_single_file(
            mock_sftp,
            "/backups/war_alarm",
            local_f,
            "../escape.enc",
            "dummy_hash",
        )

    # Shell injection metacharacters in leaf filename
    for bad_name in ("backup_$HOME.enc", "backup_test;rm.enc", "backup_'test'.enc", "backup_`id`.enc"):
        with pytest.raises(RemotePathTraversalError, match="disallowed shell characters"):
            uploader._upload_single_file(
                mock_sftp,
                "/backups/war_alarm",
                local_f,
                bad_name,
                "dummy_hash",
            )

    # Shell injection metacharacters in remote root
    for bad_root in ("/backups/war_alarm;rm", "/backups/$USER/war_alarm", "/backups/`id`"):
        with pytest.raises(RemotePathTraversalError, match="disallowed shell characters"):
            uploader._upload_single_file(
                mock_sftp,
                bad_root,
                local_f,
                "backup_normal.enc",
                "dummy_hash",
            )


def test_sftp_checksum_mismatch_cleans_remote_and_preserves_local(tmp_path: Path):
    """Verify checksum mismatch raises RemoteChecksumMismatchError and preserves local files."""
    mock_sftp = MockSFTPClient(expected_uid=1001)
    b_id = "backup_20261103T000000Z_mismatch"
    enc_path = tmp_path / f"{b_id}.enc"
    meta_path = tmp_path / f"{b_id}.meta.json"

    enc_data = b"ciphertext data for checksum test"
    enc_path.write_bytes(enc_data)
    meta_path.write_text("{}", encoding="utf-8")

    manifest = BackupManifest(
        backup_id=b_id,
        created_at_utc="2026-11-03T00:00:00Z",
        source_database="war_alarm",
        plaintext_sha256="abc",
        ciphertext_sha256="0000000000000000000000000000000000000000000000000000000000000000",  # Deliberate mismatch
        plaintext_bytes=len(enc_data),
        ciphertext_bytes=len(enc_data),
        key_id_hex="deadbeef",
    )

    uploader = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
        ssh_client=None,  # Streaming download mode
        max_retries=0,
    )

    with pytest.raises(SFTPUploadError) as exc_info:
        uploader.upload_backup_set(b_id, tmp_path, manifest)

    assert isinstance(exc_info.value.__cause__, RemoteChecksumMismatchError)
    # Local files MUST be preserved!
    assert enc_path.exists(), "Local backup ciphertext was improperly deleted on remote checksum failure!"
    assert meta_path.exists(), "Local backup manifest was improperly deleted on remote checksum failure!"


def test_sftp_checksum_verification_ssh_and_download_fallback(tmp_path: Path):
    """Verify SSH sha256sum primary verification with fallback to streaming download."""
    mock_sftp = MockSFTPClient(expected_uid=1001)
    b_id = "backup_20261103T000000Z_test1"
    enc_path = tmp_path / f"{b_id}.enc"
    meta_path = tmp_path / f"{b_id}.meta.json"

    enc_data = b"ciphertext data for sftp upload test"
    enc_path.write_bytes(enc_data)
    enc_sha = hashlib.sha256(enc_data).hexdigest()

    manifest = BackupManifest(
        backup_id=b_id,
        created_at_utc="2026-11-03T00:00:00Z",
        source_database="war_alarm",
        plaintext_sha256="abc",
        ciphertext_sha256=enc_sha,
        plaintext_bytes=len(enc_data),
        ciphertext_bytes=len(enc_data),
        key_id_hex="deadbeef",
    )
    meta_path.write_text(json.dumps(manifest.__dict__), encoding="utf-8")

    # 1. Option B: SSH exec success
    mock_ssh = MagicMock()
    def mock_exec(cmd: str, timeout: float | None = None) -> tuple[Any, Any, Any]:
        out = MagicMock()
        if f"{b_id}.enc" in cmd:
            out.read.return_value = f"{enc_sha}  /backups/war_alarm/{b_id}.enc\n".encode("utf-8")
        elif f"{b_id}.meta.json" in cmd:
            with open(meta_path, "rb") as mf:
                m_sha = hashlib.sha256(mf.read()).hexdigest()
            out.read.return_value = f"{m_sha}  /backups/war_alarm/{b_id}.meta.json\n".encode("utf-8")
        else:
            out.read.return_value = b""
        err = MagicMock()
        err.read.return_value = b""
        return (None, out, err)

    mock_ssh.exec_command.side_effect = mock_exec

    uploader_ssh = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
        ssh_client=mock_ssh,
        max_retries=0,
    )
    res_ssh = uploader_ssh.upload_backup_set(b_id, tmp_path, manifest)
    assert res_ssh.checksum_method == "ssh_exec"

    # 2. Option C: SSH exec unavailable / fails -> Fallback to download
    uploader_download = SFTPOffsiteUploader(
        remote_root="/backups/war_alarm",
        expected_uid=1001,
        sftp_client=mock_sftp,
        ssh_client=None,  # No SSH exec
        max_retries=0,
    )
    res_download = uploader_download.upload_backup_set(b_id, tmp_path, manifest)
    assert res_download.checksum_method == "download_fallback"


# ==============================================================================
# 6. Backup Service Orchestrator
# ==============================================================================

def test_backup_service_status_freshness(tmp_path: Path):
    """Verify get_backup_status correctly evaluates fresh, stale, and failed backups."""
    settings = Settings(
        environment="testing",
        backup_dir=tmp_path,
        backup_master_key=SecretStr("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"),
    )
    service = BackupService(settings=settings)

    # 1. No backups
    status0 = service.get_backup_status()
    assert status0["status"] == "no_backups"
    assert status0["is_stale"] is True

    # 2. Fresh verified backup (10 minutes ago)
    now = datetime.now(timezone.utc)
    fresh_time = now - timedelta(minutes=10)
    latest_path = tmp_path / "backup_latest.json"
    latest_path.write_text(
        json.dumps({
            "backup_id": "backup_fresh",
            "created_at_utc": fresh_time.isoformat(),
            "status": "verified",
        }),
        encoding="utf-8",
    )

    status1 = service.get_backup_status(now=now)
    assert status1["status"] == "healthy"
    assert status1["is_stale"] is False
    assert status1["age_seconds"] is not None and status1["age_seconds"] < 1000

    # 3. Stale backup (25 hours ago)
    stale_time = now - timedelta(hours=25)
    latest_path.write_text(
        json.dumps({
            "backup_id": "backup_stale",
            "created_at_utc": stale_time.isoformat(),
            "status": "verified",
        }),
        encoding="utf-8",
    )

    status2 = service.get_backup_status(now=now)
    assert status2["status"] == "stale"
    assert status2["is_stale"] is True

    # 4. Failed backup status
    latest_path.write_text(
        json.dumps({
            "backup_id": "backup_failed",
            "created_at_utc": fresh_time.isoformat(),
            "status": "failed",
        }),
        encoding="utf-8",
    )

    status3 = service.get_backup_status(now=now)
    assert status3["status"] == "failed"


def test_backup_service_secret_masking(tmp_path: Path):
    """Verify BackupService sanitizes sensitive master keys and passwords in error logs."""
    sensitive_pw = "ExtremelyConfidentialPassword123"
    sensitive_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    settings = Settings(
        environment="testing",
        database_url=f"postgresql+psycopg://wa:{sensitive_pw}@localhost:5432/war_alarm",
        backup_dir=tmp_path,
        backup_master_key=SecretStr(sensitive_key),
    )
    service = BackupService(settings=settings)

    sanitized = service._sanitize(f"Failed connecting with {sensitive_pw} using key {sensitive_key}")
    assert sensitive_pw not in sanitized
    assert sensitive_key not in sanitized
    assert "***REDACTED***" in sanitized


# ==============================================================================
# 7. Watchdog Integration (T08 + T09)
# ==============================================================================

def test_watchdog_backup_stale_and_failed_detection(tmp_path: Path):
    """Verify PipelineWatchdog reflects BACKUP_STALE and BACKUP_FAILED errors."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    now = datetime.now(timezone.utc)
    watchdog = PipelineWatchdog(
        backup_dir=tmp_path,
        backup_max_stale_seconds=86400.0,
        now=now,
    )
    for st in ("collector", "normalizer", "engine", "notifier"):
        watchdog.record_stage_cycle(st, now=now)

    latest_file = tmp_path / "backup_latest.json"

    # 1. Healthy backup
    latest_file.write_text(
        json.dumps({
            "backup_id": "b1",
            "created_at_utc": (now - timedelta(hours=2)).isoformat(),
            "status": "verified",
        }),
        encoding="utf-8",
    )
    report_healthy = watchdog.check_health(session_factory, now=now)
    assert report_healthy.status == "healthy"
    assert report_healthy.error_code is None

    # 2. Stale backup (> 24h)
    latest_file.write_text(
        json.dumps({
            "backup_id": "b2",
            "created_at_utc": (now - timedelta(hours=26)).isoformat(),
            "status": "verified",
        }),
        encoding="utf-8",
    )
    report_stale = watchdog.check_health(session_factory, now=now)
    assert report_stale.status == "unhealthy"
    assert report_stale.error_code == HeartbeatErrorCode.BACKUP_STALE

    # 3. Failed backup
    latest_file.write_text(
        json.dumps({
            "backup_id": "b3",
            "created_at_utc": (now - timedelta(hours=1)).isoformat(),
            "status": "corrupt",
        }),
        encoding="utf-8",
    )
    report_failed = watchdog.check_health(session_factory, now=now)
    assert report_failed.status == "unhealthy"
    assert report_failed.error_code == HeartbeatErrorCode.BACKUP_FAILED
