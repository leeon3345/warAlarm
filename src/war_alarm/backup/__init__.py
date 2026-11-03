"""Backup and recovery automation module (T09)."""

from __future__ import annotations

from war_alarm.backup.crypto import (
    CONFIGURED_CHUNK_CEILING,
    HARD_CHUNK_CEILING,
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
    DestructiveRestoreGuardError,
    DisasterRecoveryRestorer,
    DrillVerificationFailedError,
    DrillVerificationReport,
    RestoreError,
    canonicalize_endpoint,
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
    SFTPUploadResult,
    SymlinkSecurityError,
    UnverifiedRemoteStorageError,
)

__all__ = [
    "HEADER_SIZE",
    "MAGIC",
    "MAX_CHUNKS_PER_BACKUP",
    "BackupCryptoError",
    "BackupDecryptionError",
    "BackupDumperError",
    "BackupManifest",
    "BackupService",
    "BackupServiceError",
    "BackupTruncatedError",
    "ChunkLimitExceededError",
    "CONFIGURED_CHUNK_CEILING",
    "DestructiveRestoreGuardError",
    "DisasterRecoveryRestorer",
    "DrillVerificationFailedError",
    "DrillVerificationReport",
    "HARD_CHUNK_CEILING",
    "InsecureKeyringPermissionError",
    "KeyNotFoundError",
    "KeyringCollisionError",
    "KeyringManager",
    "LockWaitTimeoutError",
    "PgDumper",
    "RemoteChecksumMismatchError",
    "RemotePathTraversalError",
    "RestoreError",
    "RetentionLockError",
    "RetentionManager",
    "RetentionReport",
    "SFTPOffsiteUploader",
    "SFTPUploadError",
    "SFTPUploadResult",
    "SymlinkSecurityError",
    "UnverifiedRemoteStorageError",
    "canonicalize_endpoint",
    "compute_key_id",
    "decrypt_stream",
    "encrypt_stream",
    "generate_backup_id",
    "isolated_pgpassfile",
]
