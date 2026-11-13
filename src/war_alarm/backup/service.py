"""High-level orchestration service for backup, retention, DR drills, and offsite sync.

Implements Blueprint Section 9:
- Cohesive facade coordinating dumper, crypto, retention, restorer, and sftp uploader
- Safe key extraction and KeyringManager lifecycle
- Absolute secrets masking on all log messages and exception outputs (sanitize_error_message)
- Non-blocking lock synchronization preventing concurrent backup operations
- Health telemetry reporting for T08 Watchdog and CLI inspection
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from war_alarm.backup.crypto import (
    KeyringManager,
)
from war_alarm.backup.dumper import (
    BackupDumperError,
    BackupManifest,
    PgDumper,
)
from war_alarm.backup.restorer import (
    DisasterRecoveryRestorer,
    DrillVerificationReport,
    RestoreError,
)
from war_alarm.backup.retention import (
    RetentionManager,
    RetentionReport,
)
from war_alarm.backup.sftp import (
    SFTPClientProtocol,
    SFTPFetchResult,
    SFTPOffsiteUploader,
    SFTPUploadError,
    SFTPUploadResult,
    SSHExecProtocol,
    open_paramiko_sftp_client,
)
from war_alarm.config import Settings, get_settings
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class BackupServiceError(Exception):
    """Base exception for BackupService operations."""


class BackupService:
    """Unified service facade for database backup, retention, offsite sync, and DR drills."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        keyring_manager: KeyringManager | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.backup_dir = Path(self.settings.backup_dir).resolve()
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # Initialize keyring manager
        if keyring_manager is not None:
            self.keyring_manager = keyring_manager
        else:
            raw_master = (
                self.settings.backup_master_key.get_secret_value()
                if self.settings.backup_master_key
                else None
            )
            raw_keyring = (
                self.settings.backup_keyring.get_secret_value()
                if self.settings.backup_keyring
                else None
            )
            self.keyring_manager = KeyringManager.from_env_or_config(
                master_key_raw=raw_master,
                keyring_json_raw=raw_keyring,
            )

        self._secrets_to_mask: list[str] = []
        if self.settings.backup_master_key:
            self._secrets_to_mask.append(self.settings.backup_master_key.get_secret_value())
        if self.settings.backup_sftp_password:
            self._secrets_to_mask.append(self.settings.backup_sftp_password.get_secret_value())

        # Extract DB password for masking
        try:
            parsed_db = urlsplit(self.settings.database_url)
            if parsed_db.password:
                self._secrets_to_mask.append(parsed_db.password)
        except Exception:
            pass

        self.retention_manager = RetentionManager(
            self.backup_dir,
            retention_days=self.settings.backup_retention_days,
            min_count=self.settings.backup_retention_min_count,
        )

    def _sanitize(self, message: str) -> str:
        """Sanitize error messages and logs against sensitive database credentials and keys."""
        return sanitize_error_message(message, extra_secrets=self._secrets_to_mask)

    def create_backup(
        self,
        *,
        is_weekly: bool = False,
        run_sftp: bool = True,
        sftp_client: SFTPClientProtocol | None = None,
        ssh_client: SSHExecProtocol | None = None,
    ) -> BackupManifest:
        """Execute a full database dump, AES-256-GCM encryption, manifest generation, and retention."""
        logger.info("Initiating logical backup (is_weekly=%s)", is_weekly)
        try:
            dumper = PgDumper(
                database_url=self.settings.database_url,
                backup_dir=self.backup_dir,
                keyring_manager=self.keyring_manager,
                lock_wait_timeout_ms=self.settings.backup_lock_wait_timeout_ms,
                timeout_sec=self.settings.backup_timeout_sec,
                max_chunks=self.settings.backup_max_chunks,
            )
            manifest = dumper.create_backup(is_weekly=is_weekly)

            # Perform retention cleanup
            try:
                retention_report = self.retention_manager.prune()
                logger.info(
                    "Retention completed: pruned %d, retained %d backups",
                    retention_report.pruned_count,
                    retention_report.retained_count,
                )
            except Exception as exc:
                clean_err = self._sanitize(f"Retention warning: {exc}")
                logger.warning("Retention evaluation encountered error: %s", clean_err)

            # Perform SFTP upload if requested and enabled
            if run_sftp and (self.settings.backup_sftp_enabled or sftp_client is not None):
                self.sync_sftp(
                    backup_id=manifest.backup_id,
                    sftp_client=sftp_client,
                    ssh_client=ssh_client,
                )

            return manifest

        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.error("Failed to execute database backup: %s", clean_err)
            raise BackupServiceError(f"Backup failed: {clean_err}") from exc

    def sync_sftp(
        self,
        backup_id: str | None = None,
        *,
        sftp_client: SFTPClientProtocol | None = None,
        ssh_client: SSHExecProtocol | None = None,
    ) -> SFTPUploadResult | None:
        """Upload specified or latest backup set to external SFTP storage."""
        target_id = backup_id
        if not target_id:
            status = self.get_backup_status()
            target_id = status.get("latest_backup_id")

        if not target_id:
            logger.warning("No backup found to sync to SFTP")
            return None

        meta_path = self.backup_dir / f"{target_id}.meta.json"
        if not meta_path.exists():
            raise FileNotFoundError(f"Manifest not found for backup {target_id}")

        with open(meta_path, "r", encoding="utf-8") as f:
            meta_dict = json.load(f)
            manifest = BackupManifest(**meta_dict)

        uploader_kwargs: dict[str, Any] = {
            "remote_root": self.settings.backup_sftp_remote_root,
            "expected_uid": self.settings.backup_sftp_expected_uid,
            "ssh_client": ssh_client,
            "max_disk_usage_pct": self.settings.backup_sftp_max_disk_usage_pct,
            "min_free_margin_bytes": self.settings.backup_sftp_min_free_margin_bytes,
            "max_set_bytes": self.settings.backup_sftp_max_set_bytes,
        }

        try:
            if sftp_client is not None:
                uploader = SFTPOffsiteUploader(
                    sftp_client=sftp_client,
                    require_capacity_check=False,
                    **uploader_kwargs,
                )
                return uploader.upload_backup_set(
                    backup_id=target_id,
                    backup_dir=self.backup_dir,
                    manifest=manifest,
                    sftp=sftp_client,
                )

            raw_pw = (
                self.settings.backup_sftp_password.get_secret_value()
                if self.settings.backup_sftp_password
                else None
            )
            with open_paramiko_sftp_client(
                host=self.settings.backup_sftp_host,
                port=self.settings.backup_sftp_port,
                username=self.settings.backup_sftp_username,
                password=raw_pw,
                key_path=self.settings.backup_sftp_key_path,
                known_hosts_path=self.settings.backup_sftp_known_hosts_path,
            ) as real_sftp:
                uploader = SFTPOffsiteUploader(
                    sftp_client=real_sftp,
                    require_capacity_check=True,
                    **uploader_kwargs,
                )
                return uploader.upload_backup_set(
                    backup_id=target_id,
                    backup_dir=self.backup_dir,
                    manifest=manifest,
                    sftp=real_sftp,
                )
        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.error("SFTP offsite sync failed for %s: %s", target_id, clean_err)
            raise BackupServiceError(f"SFTP sync failed for {target_id}: {clean_err}") from exc

    def fetch_sftp(
        self,
        backup_id: str,
        *,
        remote_root: str = "/restore",
        backup_dir: Path | None = None,
        sftp_client: SFTPClientProtocol | None = None,
        run_drill: bool = False,
        target_database_url: str | None = None,
        allow_destructive_restore: bool = False,
        drop_after_drill: bool = True,
    ) -> dict[str, Any]:
        """Download and verify a staged backup set from SFTP `/restore`, optionally invoking DR restore."""
        target_dir = Path(backup_dir).resolve() if backup_dir is not None else self.backup_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        try:
            if sftp_client is not None:
                uploader = SFTPOffsiteUploader(
                    remote_root=remote_root,
                    expected_uid=self.settings.backup_sftp_expected_uid,
                    sftp_client=sftp_client,
                )
                fetch_res: SFTPFetchResult = uploader.fetch_backup_set(
                    backup_id=backup_id,
                    backup_dir=target_dir,
                    sftp=sftp_client,
                )
            else:
                raw_pw = (
                    self.settings.backup_sftp_password.get_secret_value()
                    if self.settings.backup_sftp_password
                    else None
                )
                with open_paramiko_sftp_client(
                    host=self.settings.backup_sftp_host,
                    port=self.settings.backup_sftp_port,
                    username=self.settings.backup_sftp_username,
                    password=raw_pw,
                    key_path=self.settings.backup_sftp_key_path,
                    known_hosts_path=self.settings.backup_sftp_known_hosts_path,
                ) as real_sftp:
                    uploader = SFTPOffsiteUploader(
                        remote_root=remote_root,
                        expected_uid=self.settings.backup_sftp_expected_uid,
                        sftp_client=real_sftp,
                    )
                    fetch_res = uploader.fetch_backup_set(
                        backup_id=backup_id,
                        backup_dir=target_dir,
                        sftp=real_sftp,
                    )
        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.error("SFTP fetch failed for %s: %s", backup_id, clean_err)
            raise BackupServiceError(f"SFTP fetch failed for {backup_id}: {clean_err}") from exc

        drill_report: DrillVerificationReport | None = None
        if run_drill or target_database_url is not None:
            restorer = DisasterRecoveryRestorer(
                drill_database_url=target_database_url or self.settings.restore_drill_database_url,
                operational_database_url=self.settings.database_url,
                protected_database_urls=(self.settings.test_database_url,),
                drill_admin_url=self.settings.restore_drill_admin_url,
                expected_drill_cluster_id=self.settings.restore_drill_expected_cluster_id,
                operational_cluster_id=self.settings.operational_cluster_system_identifier,
                optional_guc_marker=self.settings.restore_drill_required_role,
                keyring_manager=self.keyring_manager,
                timeout_sec=self.settings.backup_timeout_sec,
            )
            drill_report = restorer.restore_and_verify(
                backup_id=backup_id,
                backup_dir=target_dir,
                target_database_url=target_database_url,
                allow_destructive_restore=allow_destructive_restore,
                drop_after_drill=drop_after_drill,
            )

        return {
            "fetch": asdict(fetch_res),
            "drill_report": asdict(drill_report) if drill_report is not None else None,
        }

    def restore_drill(
        self,
        backup_id: str | None = None,
        *,
        allow_destructive_restore: bool = False,
    ) -> DrillVerificationReport:
        """Execute ephemeral DR drill in isolated database and perform catalog privilege audit."""
        target_id = backup_id
        if not target_id:
            status = self.get_backup_status()
            target_id = status.get("latest_backup_id")

        if not target_id:
            raise RestoreError("No backup available to perform DR drill")

        logger.info("Starting DR drill validation for backup %s", target_id)
        restorer = DisasterRecoveryRestorer(
            drill_database_url=self.settings.restore_drill_database_url,
            operational_database_url=self.settings.database_url,
            protected_database_urls=(self.settings.test_database_url,),
            drill_admin_url=self.settings.restore_drill_admin_url,
            expected_drill_cluster_id=self.settings.restore_drill_expected_cluster_id,
            operational_cluster_id=self.settings.operational_cluster_system_identifier,
            optional_guc_marker=self.settings.restore_drill_required_role,
            keyring_manager=self.keyring_manager,
            timeout_sec=self.settings.backup_timeout_sec,
        )

        try:
            report = restorer.restore_and_verify(
                backup_id=target_id,
                backup_dir=self.backup_dir,
                allow_destructive_restore=allow_destructive_restore,
            )
            logger.info("DR drill finished for %s with status=%s", target_id, report.status)
            return report
        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.error("DR drill validation failed for %s: %s", target_id, clean_err)
            raise

    def prune_backups(self) -> RetentionReport:
        """Evaluate retention policy and prune expired local backups."""
        try:
            return self.retention_manager.prune()
        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.error("Backup pruning failed: %s", clean_err)
            raise BackupServiceError(f"Pruning failed: {clean_err}") from exc

    def get_backup_status(self, now: datetime | None = None) -> dict[str, Any]:
        """Inspect latest backup status and evaluate freshness for monitoring."""
        eval_time = now or datetime.now(timezone.utc)
        latest_file = self.backup_dir / "backup_latest.json"

        all_backups = self.retention_manager.list_backups()
        total_count = len(all_backups)

        if not latest_file.exists():
            return {
                "latest_backup_id": None,
                "latest_created_at_utc": None,
                "status": "no_backups",
                "age_seconds": None,
                "is_stale": True,
                "total_backups_count": total_count,
            }

        try:
            with open(latest_file, "r", encoding="utf-8") as f:
                latest_data = json.load(f)

            backup_id = latest_data.get("backup_id")
            raw_dt = latest_data.get("created_at_utc")
            b_status = latest_data.get("status", "unknown")

            age_seconds = None
            is_stale = True

            if raw_dt:
                created_dt = datetime.fromisoformat(raw_dt)
                age_seconds = (eval_time - created_dt).total_seconds()
                # Default stale threshold is 24 hours (86400 seconds)
                is_stale = age_seconds > 86400.0

            overall_status = "healthy"
            if b_status != "verified":
                overall_status = "failed"
            elif is_stale:
                overall_status = "stale"

            return {
                "latest_backup_id": backup_id,
                "latest_created_at_utc": raw_dt,
                "status": overall_status,
                "age_seconds": age_seconds,
                "is_stale": is_stale,
                "total_backups_count": total_count,
                "manifest_status": b_status,
            }
        except Exception as exc:
            clean_err = self._sanitize(str(exc))
            logger.warning("Failed to parse backup_latest.json: %s", clean_err)
            return {
                "latest_backup_id": None,
                "latest_created_at_utc": None,
                "status": "failed",
                "age_seconds": None,
                "is_stale": True,
                "total_backups_count": total_count,
                "error": clean_err,
            }
