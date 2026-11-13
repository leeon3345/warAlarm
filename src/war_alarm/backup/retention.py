"""Retention and rotation management for T09 database backups.

Implements Blueprint Section 9.1 & 9.2:
- Retention by age (default 14 days) and count
- Absolute Safety Floor: under all circumstances, retain at least min_count (default 5) verified backups
- Concurrency protection via non-blocking fcntl.flock on .backup.lock
- Strict directory containment validation (is_relative_to) preventing path traversal
- Atomic set pruning: .enc and .meta.json are removed together
- Stale .tmp file garbage collection for crashed processes
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class RetentionLockError(Exception):
    """Raised when backup retention cannot acquire the exclusive process lock."""


@dataclass(frozen=True)
class RetentionReport:
    """Summary of retention evaluation and pruned files."""

    evaluated_at_utc: str
    total_found: int
    verified_found: int
    pruned_count: int
    retained_count: int
    pruned_backup_ids: tuple[str, ...]
    freed_bytes: int


class RetentionManager:
    """Evaluates and prunes local backup sets according to safety policy."""

    def __init__(
        self,
        backup_dir: Path,
        *,
        retention_days: int = 14,
        min_count: int = 5,
        lock_file_name: str = ".backup.lock",
    ) -> None:
        self.backup_dir = backup_dir.resolve()
        self.retention_days = max(1, retention_days)
        self.min_count = max(1, min_count)
        self.lock_path = self.backup_dir / lock_file_name

        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def list_backups(self) -> list[dict[str, Any]]:
        """List all valid backup sets in backup_dir sorted from newest to oldest."""
        backups = []
        meta_candidates = sorted(
            {
                *self.backup_dir.glob("war_alarm_*.meta.json"),
                *self.backup_dir.glob("backup_*.meta.json"),
            }
        )
        for meta_file in meta_candidates:
            if meta_file.name.endswith(".tmp"):
                continue

            backup_id = meta_file.name[: -len(".meta.json")]
            enc_file = self.backup_dir / f"{backup_id}.enc"

            if not enc_file.exists():
                continue

            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    manifest_data = json.load(f)

                # Basic schema validation
                if manifest_data.get("backup_id") != backup_id or manifest_data.get("status") != "verified":
                    continue

                created_at_raw = manifest_data.get("created_at_utc")
                dt = datetime.fromisoformat(created_at_raw) if created_at_raw else datetime.fromtimestamp(enc_file.stat().st_mtime, timezone.utc)

                backups.append(
                    {
                        "backup_id": backup_id,
                        "created_at": dt,
                        "manifest": manifest_data,
                        "meta_path": meta_file,
                        "enc_path": enc_file,
                        "size_bytes": enc_file.stat().st_size,
                    }
                )
            except Exception as exc:
                logger.warning("Failed to parse backup manifest %s: %s", meta_file, exc)

        backups.sort(key=lambda b: b["created_at"], reverse=True)
        return backups

    def prune_expired_backups(self, now: datetime | None = None) -> RetentionReport:
        """Prune backups older than retention_days while strictly preserving min_count verified backups."""
        eval_time = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        cutoff_date = eval_time - timedelta(days=self.retention_days)

        lock_fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                raise RetentionLockError("Could not acquire retention lock; another backup or pruning job is running") from exc

            backups = self.list_backups()
            total_verified = len(backups)

            # Strictly protect the newest min_count backups regardless of age
            protected_backups = backups[: self.min_count]
            candidates = backups[self.min_count :]

            pruned_ids = []
            freed_bytes = 0

            for b in candidates:
                if b["created_at"] < cutoff_date:
                    enc_path = b["enc_path"]
                    meta_path = b["meta_path"]

                    # Directory containment assertion
                    assert enc_path.resolve().is_relative_to(self.backup_dir)
                    assert meta_path.resolve().is_relative_to(self.backup_dir)

                    freed_bytes += b["size_bytes"]
                    try:
                        if enc_path.exists():
                            enc_path.unlink()
                        if meta_path.exists():
                            meta_path.unlink()
                        pruned_ids.append(b["backup_id"])
                        logger.info("Pruned expired backup set: %s", b["backup_id"])
                    except Exception as exc:
                        logger.error("Failed to delete expired backup %s: %s", b["backup_id"], exc)

            # Also clean up stale .tmp files older than 1 hour
            self._cleanup_stale_temp_files(eval_time)

            retained_count = total_verified - len(pruned_ids)

            return RetentionReport(
                evaluated_at_utc=eval_time.isoformat(),
                total_found=total_verified,
                verified_found=total_verified,
                pruned_count=len(pruned_ids),
                retained_count=retained_count,
                pruned_backup_ids=tuple(pruned_ids),
                freed_bytes=freed_bytes,
            )
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(lock_fd)

    prune = prune_expired_backups

    def _cleanup_stale_temp_files(self, now: datetime) -> None:
        """Remove orphan .tmp files left over from aborted or crashed runs (> 1 hour old).

        Active Process Protection:
        Attempts non-blocking fcntl.flock on each .tmp file before evaluating age.
        If a file is currently locked by an active backup process, it is strictly skipped.
        """
        cutoff_mtime = (now - timedelta(hours=1)).timestamp()
        for tmp_file in self.backup_dir.glob("*.tmp"):
            try:
                try:
                    fd = os.open(tmp_file, os.O_RDWR)
                except OSError:
                    # File cannot be opened (e.g. permission or in-use), skip safely
                    continue

                try:
                    # Attempt non-blocking exclusive lock
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except (BlockingIOError, OSError):
                        # Actively held by running backup dumper -> strictly protect!
                        logger.debug("Skipping active in-progress backup temp file: %s", tmp_file)
                        continue

                    # If lock acquired, evaluate mtime
                    st = os.fstat(fd)
                    if st.st_mtime < cutoff_mtime:
                        tmp_file.unlink()
                        logger.debug("Cleaned up orphaned stale temporary file: %s", tmp_file)

                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except Exception:
                        pass
                finally:
                    os.close(fd)
            except Exception as exc:
                logger.debug("Failed to inspect/remove tmp file %s: %s", tmp_file, exc)
