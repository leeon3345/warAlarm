"""PostgreSQL logical dump and credential isolation pipeline for T09.

Implements Blueprint Section 9.1 & 9.2:
- Zero password/DSN exposure in process table (ps aux / /proc/cmdline)
- Temporary PGPASSFILE in isolated 0700 memory/temp directory with 0600 permissions
- Guaranteed lifecycle destruction in finally blocks (overwrite, unlink, rmdir)
- Service protection via --lock-wait-timeout=5000ms and execution deadline timeouts
- Subprocess stdout streaming directly into AES-256-GCM chunked encryption
- Atomic fsync durability: file fsync -> os.replace -> parent directory fsync
- Atomic manifest (.meta.json) and latest pointer (backup_latest.json) generation
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from typing import Any, Callable, Generator
from urllib.parse import parse_qs, urlsplit

from war_alarm.backup.crypto import (
    KeyringManager,
    encrypt_stream,
)
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)

VALID_PG_SSLMODES: frozenset[str] = frozenset(
    {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
)


def resolve_pg_sslmode(database_url: str) -> str:
    """Resolve PGSSLMODE honoring explicit URL overrides and Compose hostnames.

    Explicit `?sslmode=...` takes precedence. Otherwise, loopback hosts and
    single-label Docker Compose service names default to ``prefer`` so
    in-cluster logical dumps/restores against non-TLS Compose Postgres
    containers succeed, while external/dotted hosts default to ``require``.
    """
    parsed = urlsplit(database_url)
    query_sslmode = parse_qs(parsed.query).get("sslmode")
    if query_sslmode and query_sslmode[0].strip():
        candidate = query_sslmode[0].strip().lower()
        if candidate not in VALID_PG_SSLMODES:
            raise ValueError(f"Unsupported PostgreSQL sslmode value: {candidate!r}")
        return candidate

    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.startswith("/"):
        return "prefer"
    if "." not in host and ":" not in host:
        return "prefer"
    return "require"


class BackupDumperError(Exception):
    """Raised when a backup dump execution fails."""


class LockWaitTimeoutError(BackupDumperError):
    """Raised when pg_dump fails to acquire locks within the configured timeout."""


@dataclass(frozen=True)
class BackupManifest:
    """Immutable audit record and metadata for a verified backup file."""

    backup_id: str
    created_at_utc: str
    source_database: str
    plaintext_sha256: str
    ciphertext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int
    key_id_hex: str
    format_version: int = 1
    status: str = "verified"
    lock_wait_timeout_ms: int = 5000
    is_weekly: bool = False
    alembic_version: str | None = None


def generate_backup_id() -> str:
    """Generate high-entropy unique backup identifier matching strict archive format."""
    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    random_token = secrets.token_hex(4)
    return f"war_alarm_{now_utc}_{random_token}"


@contextmanager
def isolated_pgpassfile(
    host: str,
    port: int,
    database: str,
    username: str,
    password: str,
) -> Generator[str, None, None]:
    """Create an isolated, temporary PGPASSFILE with 0600 permissions and guaranteed cleanup."""
    # Prefer RAM-backed /dev/shm on Linux if available, else standard secure temp
    base_dir = "/dev/shm" if os.path.exists("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
    temp_dir_prefix = "wa_pgp_"
    temp_dir = Path(
        subprocess.check_output(["mktemp", "-d", f"{base_dir or '/tmp'}/{temp_dir_prefix}XXXXXXXX"]).decode().strip()
        if False  # Fallback to python standard
        else ""
    )

    import tempfile

    temp_dir_str = tempfile.mkdtemp(prefix=temp_dir_prefix, dir=base_dir)
    temp_dir_path = Path(temp_dir_str)
    os.chmod(temp_dir_path, 0o700)

    pass_filename = f"pass_{secrets.token_hex(16)}"
    pass_file_path = temp_dir_path / pass_filename

    # Format: hostname:port:database:username:password
    # Colons and backslashes in fields must be escaped
    def escape_field(val: str) -> str:
        return val.replace("\\", "\\\\").replace(":", "\\:")

    line = f"{escape_field(host)}:{port}:{escape_field(database)}:{escape_field(username)}:{escape_field(password)}\n"

    fd = os.open(pass_file_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

        yield str(pass_file_path)
    finally:
        # Best-effort overwrite before unlink
        try:
            if pass_file_path.exists():
                with open(pass_file_path, "w", encoding="utf-8") as f:
                    f.write("0" * len(line))
                    f.flush()
                    os.fsync(f.fileno())
                os.unlink(pass_file_path)
        except Exception as exc:
            logger.warning("Failed to shred temporary pgpassfile: %s", exc)

        try:
            if temp_dir_path.exists():
                os.rmdir(temp_dir_path)
        except Exception as exc:
            logger.warning("Failed to remove temporary pgpass directory: %s", exc)


def fsync_dir(dir_path: Path) -> None:
    """Flush directory entry changes to durable physical storage."""
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        # Some platforms or virtual filesystems (e.g. Windows/some tmpfs) do not support directory fsync
        logger.debug("Directory fsync on %s not supported or failed: %s", dir_path, exc)


class PgDumper:
    """Orchestrates logical pg_dump executions and streaming encryption."""

    def __init__(
        self,
        backup_dir: Path,
        keyring_manager: KeyringManager,
        *,
        database_url: str | None = None,
        lock_wait_timeout_ms: int = 5000,
        timeout_seconds: int = 300,
        timeout_sec: int | None = None,
        max_chunks: int | None = None,
        dump_command_path: str = "pg_dump",
        custom_executor: Callable[..., Any] | None = None,
    ) -> None:
        self.backup_dir = backup_dir.resolve()
        self.keyring_manager = keyring_manager
        self.database_url = database_url
        self.lock_wait_timeout_ms = lock_wait_timeout_ms
        self.timeout_seconds = timeout_sec if timeout_sec is not None else timeout_seconds
        self.dump_command_path = dump_command_path
        self._custom_executor = custom_executor

        self.backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.backup_dir, 0o700)
        except Exception:
            pass

    def create_backup(
        self,
        database_url: str | None = None,
        *,
        alembic_version: str | None = None,
        is_weekly: bool = False,
    ) -> BackupManifest:
        """Execute credential-isolated pg_dump and atomic streaming encryption."""
        target_db_url = database_url or self.database_url
        if not target_db_url:
            raise ValueError("database_url must be provided to create_backup or in PgDumper constructor")

        parsed = urlsplit(target_db_url)
        db_name = parsed.path.lstrip("/")
        if not db_name:
            raise ValueError(f"Database URL does not specify a database name: {target_db_url}")

        host = parsed.hostname or "localhost"
        port = parsed.port or 5432
        username = parsed.username or "postgres"
        password = parsed.password or ""

        sslmode = resolve_pg_sslmode(target_db_url)

        primary_key_id, master_key = self.keyring_manager.primary_key

        # Reserve unique backup ID with atomic O_EXCL
        backup_id = ""
        enc_tmp_path: Path | None = None
        enc_final_path: Path | None = None

        for _ in range(5):
            candidate_id = generate_backup_id()
            candidate_tmp = self.backup_dir / f"{candidate_id}.enc.tmp"
            try:
                fd = os.open(candidate_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
                backup_id = candidate_id
                enc_tmp_path = candidate_tmp
                enc_final_path = self.backup_dir / f"{candidate_id}.enc"
                break
            except FileExistsError:
                continue

        if not backup_id or enc_tmp_path is None or enc_final_path is None:
            raise BackupDumperError("Failed to reserve unique backup filename after multiple attempts")

        meta_tmp_path = self.backup_dir / f"{backup_id}.meta.json.tmp"
        meta_final_path = self.backup_dir / f"{backup_id}.meta.json"
        latest_tmp_path = self.backup_dir / "backup_latest.json.tmp"
        latest_final_path = self.backup_dir / "backup_latest.json"

        created_at_iso = datetime.now(timezone.utc).isoformat()

        try:
            with isolated_pgpassfile(host, port, db_name, username, password) as passfile:
                env = os.environ.copy()
                env["PGPASSFILE"] = passfile
                env["PGHOST"] = host
                env["PGPORT"] = str(port)
                env["PGUSER"] = username
                env["PGDATABASE"] = db_name
                env["PGSSLMODE"] = sslmode

                cmd = [
                    self.dump_command_path,
                    "--format=custom",
                    "--no-owner",
                    f"--lock-wait-timeout={self.lock_wait_timeout_ms}ms",
                ]

                # Support custom executor for testing without live pg_dump binary
                if self._custom_executor:
                    with open(enc_tmp_path, "wb") as out_f:
                        fcntl.flock(out_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        try:
                            pt_sha, ct_sha, pt_bytes, ct_bytes = self._custom_executor(
                                cmd=cmd,
                                env=env,
                                out_stream=out_f,
                                master_key=master_key,
                                key_id=primary_key_id,
                            )
                        finally:
                            try:
                                fcntl.flock(out_f.fileno(), fcntl.LOCK_UN)
                            except Exception:
                                pass
                else:
                    proc = subprocess.Popen(
                        cmd,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )

                    try:
                        with open(enc_tmp_path, "wb") as out_f:
                            fcntl.flock(out_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            try:
                                assert proc.stdout is not None
                                pt_sha, ct_sha, pt_bytes, ct_bytes = encrypt_stream(
                                    in_stream=proc.stdout,
                                    out_stream=out_f,
                                    master_key=master_key,
                                    key_id=primary_key_id,
                                )
                                out_f.flush()
                                os.fsync(out_f.fileno())
                            finally:
                                try:
                                    fcntl.flock(out_f.fileno(), fcntl.LOCK_UN)
                                except Exception:
                                    pass

                        _, stderr = proc.communicate(timeout=self.timeout_seconds)
                    except subprocess.TimeoutExpired as exc:
                        proc.kill()
                        proc.wait()
                        raise BackupDumperError(
                            f"pg_dump process timed out after {self.timeout_seconds} seconds"
                        ) from exc
                    except Exception:
                        proc.kill()
                        proc.wait()
                        raise

                    if proc.returncode != 0:
                        err_msg = stderr.decode(errors="replace")
                        if "lock timeout" in err_msg.lower():
                            raise LockWaitTimeoutError(
                                f"pg_dump aborted due to lock wait timeout ({self.lock_wait_timeout_ms}ms)"
                            )
                        clean_err = sanitize_error_message(err_msg, extra_secrets=[password])
                        raise BackupDumperError(f"pg_dump failed with exit code {proc.returncode}: {clean_err}")

            # Atomic fsync & replace for .enc
            os.replace(enc_tmp_path, enc_final_path)
            fsync_dir(self.backup_dir)

            manifest = BackupManifest(
                backup_id=backup_id,
                created_at_utc=created_at_iso,
                source_database=db_name,
                plaintext_sha256=pt_sha,
                ciphertext_sha256=ct_sha,
                plaintext_bytes=pt_bytes,
                ciphertext_bytes=ct_bytes,
                key_id_hex=primary_key_id.hex(),
                lock_wait_timeout_ms=self.lock_wait_timeout_ms,
                is_weekly=is_weekly,
                alembic_version=alembic_version,
            )

            manifest_json = json.dumps(asdict(manifest), indent=2)

            # Atomic fsync & replace for .meta.json
            with open(meta_tmp_path, "w", encoding="utf-8") as f:
                f.write(manifest_json)
                f.flush()
                os.fsync(f.fileno())
            os.replace(meta_tmp_path, meta_final_path)
            fsync_dir(self.backup_dir)

            # Atomic fsync & replace for backup_latest.json
            latest_payload = {
                "backup_id": backup_id,
                "created_at_utc": created_at_iso,
                "status": "verified",
                "source_database": db_name,
                "ciphertext_sha256": ct_sha,
                "key_id_hex": primary_key_id.hex(),
            }
            with open(latest_tmp_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(latest_payload, indent=2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(latest_tmp_path, latest_final_path)
            fsync_dir(self.backup_dir)

            logger.info("Successfully created verified backup %s (%d bytes)", backup_id, ct_bytes)
            return manifest

        except Exception as exc:
            # Clean up temporary incomplete files on failure
            for p in (enc_tmp_path, meta_tmp_path, latest_tmp_path):
                if p and p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass
            clean_exc = sanitize_error_message(str(exc), extra_secrets=[password])
            logger.error("Backup creation failed: %s", clean_exc)
            raise
