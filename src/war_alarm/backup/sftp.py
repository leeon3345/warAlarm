"""SFTP offsite backup uploader with strict permissions, symlink defense, and integrity verification.

Implements Blueprint Section 9.1 & 9.4:
- Mandatory strict traversal verification preventing symlink attacks (sftp.lstat)
- Strict mode mask verification: 0o7777 enforcement (root=0700, files=0600)
- Fail-closed UID verification against expected_uid
- Leaf-file constraint (canonical_parent == canonical_root)
- Atomic upload pipeline: canonical_tmp -> chmod 0600 -> lstat check -> rename -> lstat check
- Remote integrity check: SSH sha256sum primary, streaming download fallback
- Local backup retention safety: local files are preserved until remote verification commits
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import posixpath
import re
import secrets
import shlex
import stat
import time
from typing import Any, Protocol, runtime_checkable

from war_alarm.backup.dumper import BackupManifest
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


FORBIDDEN_SHELL_CHARS = frozenset(";`$&|*?~<>^()[]{}\\\'\"\n\r")


class SFTPUploadError(Exception):
    """Base exception for SFTP backup upload operations."""


class SymlinkSecurityError(SFTPUploadError):
    """Raised when a symlink is detected anywhere along the remote path hierarchy."""


class UnverifiedRemoteStorageError(SFTPUploadError):
    """Raised when remote directory/file permissions or ownership cannot be verified."""


class RemoteChecksumMismatchError(SFTPUploadError):
    """Raised when remote backup checksum does not match local manifest."""


class RemotePathTraversalError(SFTPUploadError):
    """Raised when path traversal or non-leaf file manipulation is detected."""


@runtime_checkable
class RemoteFileAttributes(Protocol):
    """Protocol for remote filesystem attributes returned by lstat."""

    st_mode: int
    st_uid: int
    st_size: int


@runtime_checkable
class SFTPClientProtocol(Protocol):
    """Protocol defining the required SFTP operations."""

    def lstat(self, path: str) -> Any: ...
    def put(self, localpath: str, remotepath: str) -> Any: ...
    def get(self, remotepath: str, localpath: str) -> Any: ...
    def open(self, path: str, mode: str = "r") -> Any: ...
    def chmod(self, path: str, mode: int) -> None: ...
    def rename(self, oldpath: str, newpath: str) -> None: ...
    def remove(self, path: str) -> None: ...
    def normalize(self, path: str) -> str: ...


@runtime_checkable
class SSHExecProtocol(Protocol):
    """Protocol for SSH command execution on remote host."""

    def exec_command(
        self, command: str, timeout: float | None = None
    ) -> tuple[Any, Any, Any]:
        """Execute command returning (stdin, stdout, stderr)."""
        ...


@dataclass(frozen=True)
class SFTPUploadResult:
    """Summary of a verified offsite backup transfer."""

    backup_id: str
    remote_enc_path: str
    remote_meta_path: str
    ciphertext_bytes: int
    ciphertext_sha256: str
    checksum_method: str  # "ssh_exec" or "download_fallback"
    completed_at_utc: str


class SFTPOffsiteUploader:
    """Secure offsite backup transfer client."""

    def __init__(
        self,
        *,
        remote_root: str = "/backups/war_alarm",
        expected_uid: int | None = None,
        sftp_client: SFTPClientProtocol | None = None,
        ssh_client: SSHExecProtocol | None = None,
        max_retries: int = 3,
        retry_backoff_base_sec: float = 5.0,
    ) -> None:
        self.remote_root = posixpath.normpath(remote_root.strip())
        if not self.remote_root.startswith("/"):
            raise RemotePathTraversalError(f"Remote root must be an absolute path: {remote_root}")

        self.expected_uid = expected_uid
        self.sftp_client = sftp_client
        self.ssh_client = ssh_client
        self.max_retries = max(0, max_retries)
        self.retry_backoff_base_sec = max(0.1, retry_backoff_base_sec)

    def validate_and_resolve_root(self, sftp: SFTPClientProtocol) -> str:
        """Traverse remote hierarchy, detect symlinks, and verify strict 0700 / expected_uid permissions.

        Fail-Closed: Raises UnverifiedRemoteStorageError if expected_uid is None or does not match.
        """
        if self.expected_uid is None:
            raise UnverifiedRemoteStorageError(
                "Remote storage UID verification failed: expected_uid is not configured (fail-closed)"
            )

        # 1. Step-by-step upward prefix verification
        parts = [p for p in self.remote_root.split("/") if p]
        current = ""
        prefixes = ["/"]
        for part in parts:
            current = f"{current}/{part}"
            prefixes.append(current)

        for prefix in prefixes:
            try:
                st = sftp.lstat(prefix)
            except FileNotFoundError as err:
                raise UnverifiedRemoteStorageError(
                    f"Remote path component does not exist: {prefix}"
                ) from err
            except Exception as err:
                raise UnverifiedRemoteStorageError(
                    f"Failed to lstat remote path component {prefix}: {err}"
                ) from err

            if stat.S_ISLNK(st.st_mode):
                raise SymlinkSecurityError(
                    f"Symlink detected in remote path hierarchy: {prefix}"
                )

        # 2. Canonicalize root and re-verify
        try:
            canonical_root = sftp.normalize(self.remote_root)
        except Exception:
            canonical_root = self.remote_root

        canonical_root = posixpath.normpath(canonical_root)
        st_root = sftp.lstat(canonical_root)

        if stat.S_ISLNK(st_root.st_mode):
            raise SymlinkSecurityError(
                f"Canonical remote root is a symlink: {canonical_root}"
            )

        if not stat.S_ISDIR(st_root.st_mode):
            raise UnverifiedRemoteStorageError(
                f"Remote root is not a directory: {canonical_root}"
            )

        # Exact 0o7777 mode match: 0700 (owner rwx, all other bits 0)
        mode_masked = st_root.st_mode & 0o7777
        if mode_masked != 0o0700:
            raise UnverifiedRemoteStorageError(
                f"Remote root {canonical_root} permissions {oct(mode_masked)} are not strictly 0700"
            )

        # Strict UID verification
        if st_root.st_uid != self.expected_uid:
            raise UnverifiedRemoteStorageError(
                f"Remote root {canonical_root} UID {st_root.st_uid} does not match expected UID {self.expected_uid}"
            )

        return canonical_root

    def _verify_remote_checksum(
        self,
        sftp: SFTPClientProtocol,
        canonical_file_path: str,
        expected_sha256: str,
    ) -> str:
        """Verify remote file SHA-256 using SSH exec if available, falling back to streaming download."""
        expected_sha256_lower = expected_sha256.lower().strip()

        # Option B: SSH remote command execution (sha256sum)
        if self.ssh_client is not None:
            # Reject any forbidden shell metacharacters before shell command formatting
            if any(c in FORBIDDEN_SHELL_CHARS for c in canonical_file_path):
                raise RemotePathTraversalError(
                    f"Remote path contains unsafe shell characters: {canonical_file_path}"
                )

            try:
                cmd = f"sha256sum -- {shlex.quote(canonical_file_path)}"
                _, stdout, stderr = self.ssh_client.exec_command(cmd, timeout=30.0)
                out_data = stdout.read()
                err_data = stderr.read() if hasattr(stderr, "read") else b""

                if isinstance(out_data, bytes):
                    out_text = out_data.decode("utf-8", errors="replace").strip()
                else:
                    out_text = str(out_data).strip()

                if out_text:
                    parts = out_text.split()
                    if parts:
                        remote_hash = parts[0].lower().strip()
                        if len(remote_hash) == 64:
                            if remote_hash != expected_sha256_lower:
                                raise RemoteChecksumMismatchError(
                                    f"Remote SHA-256 mismatch via SSH exec on {canonical_file_path}: "
                                    f"expected {expected_sha256_lower}, got {remote_hash}"
                                )
                            logger.info(
                                "Verified remote checksum for %s via SSH sha256sum",
                                canonical_file_path,
                            )
                            return "ssh_exec"
                logger.warning(
                    "SSH sha256sum returned unexpected output: out=%r, err=%r. Falling back to download.",
                    out_text,
                    err_data,
                )
            except RemoteChecksumMismatchError:
                raise
            except Exception as exc:
                logger.warning(
                    "SSH exec sha256sum failed: %s. Falling back to streaming download verification.",
                    exc,
                )

        # Option C: Streaming download fallback
        logger.info(
            "Verifying remote checksum for %s via streaming download fallback",
            canonical_file_path,
        )
        hasher = hashlib.sha256()
        try:
            with sftp.open(canonical_file_path, "r") as remote_file:
                while True:
                    chunk = remote_file.read(64 * 1024)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        hasher.update(chunk.encode("latin1"))
                    else:
                        hasher.update(chunk)
        except Exception as exc:
            raise SFTPUploadError(
                f"Failed to read remote file {canonical_file_path} for fallback checksum: {exc}"
            ) from exc

        calculated_hash = hasher.hexdigest().lower()
        if calculated_hash != expected_sha256_lower:
            raise RemoteChecksumMismatchError(
                f"Remote SHA-256 mismatch via streaming download for {canonical_file_path}: "
                f"expected {expected_sha256_lower}, got {calculated_hash}"
            )

        return "download_fallback"

    def _upload_single_file(
        self,
        sftp: SFTPClientProtocol,
        canonical_root: str,
        local_path: Path,
        leaf_name: str,
        expected_sha256: str,
    ) -> str:
        """Upload a single file with leaf validation, 0600 chmod, lstat verification, and atomic rename."""
        if "/" in leaf_name or "\\" in leaf_name or leaf_name in (".", ".."):
            raise RemotePathTraversalError(f"Target must be a simple leaf filename: {leaf_name}")

        if any(c in FORBIDDEN_SHELL_CHARS for c in leaf_name):
            raise RemotePathTraversalError(f"Target leaf filename contains disallowed shell characters: {leaf_name}")

        if any(c in FORBIDDEN_SHELL_CHARS for c in canonical_root):
            raise RemotePathTraversalError(f"Remote root contains disallowed shell characters: {canonical_root}")

        canonical_target = posixpath.join(canonical_root, leaf_name)
        canonical_parent = posixpath.dirname(canonical_target)
        if canonical_parent != canonical_root:
            raise RemotePathTraversalError(
                f"Leaf parent constraint violated: {canonical_parent} != {canonical_root}"
            )

        tmp_leaf = f"{leaf_name}.tmp_{secrets.token_hex(8)}"
        canonical_tmp = posixpath.join(canonical_root, tmp_leaf)

        # Pre-check for existing symlinks
        for p in (canonical_target, canonical_tmp):
            try:
                st = sftp.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    raise SymlinkSecurityError(f"Pre-existing symlink detected at {p}")
            except FileNotFoundError:
                pass

        local_size = local_path.stat().st_size

        try:
            # Step 1: Upload to temporary file
            sftp.put(str(local_path), canonical_tmp)

            # Step 2: Strict 0600 mode change
            sftp.chmod(canonical_tmp, 0o600)

            # Step 3: lstat check on temporary file
            st_tmp = sftp.lstat(canonical_tmp)
            if stat.S_ISLNK(st_tmp.st_mode):
                raise SymlinkSecurityError(f"Uploaded temp file is a symlink: {canonical_tmp}")
            if not stat.S_ISREG(st_tmp.st_mode):
                raise UnverifiedRemoteStorageError(f"Uploaded temp target is not a regular file: {canonical_tmp}")
            if (st_tmp.st_mode & 0o7777) != 0o0600:
                raise UnverifiedRemoteStorageError(
                    f"Uploaded temp file mode {oct(st_tmp.st_mode & 0o7777)} is not strictly 0600"
                )
            if self.expected_uid is not None and st_tmp.st_uid != self.expected_uid:
                raise UnverifiedRemoteStorageError(
                    f"Uploaded temp file UID {st_tmp.st_uid} does not match expected UID {self.expected_uid}"
                )

            # Step 4: Atomic rename
            sftp.rename(canonical_tmp, canonical_target)

            # Step 5: lstat check on final target
            st_target = sftp.lstat(canonical_target)
            if stat.S_ISLNK(st_target.st_mode):
                raise SymlinkSecurityError(f"Final target file is a symlink: {canonical_target}")
            if not stat.S_ISREG(st_target.st_mode):
                raise UnverifiedRemoteStorageError(f"Final target is not a regular file: {canonical_target}")
            if (st_target.st_mode & 0o7777) != 0o0600:
                raise UnverifiedRemoteStorageError(
                    f"Final target file mode {oct(st_target.st_mode & 0o7777)} is not strictly 0600"
                )
            if self.expected_uid is not None and st_target.st_uid != self.expected_uid:
                raise UnverifiedRemoteStorageError(
                    f"Final target file UID {st_target.st_uid} does not match expected UID {self.expected_uid}"
                )
            if st_target.st_size != local_size:
                raise RemoteChecksumMismatchError(
                    f"Remote file size mismatch for {canonical_target}: remote={st_target.st_size}, local={local_size}"
                )

            # Step 6: Full cryptographic checksum verification
            method = self._verify_remote_checksum(sftp, canonical_target, expected_sha256)
            return method

        except Exception:
            # Clean up temporary upload file or invalid target if left behind
            for p_clean in (canonical_tmp, canonical_target):
                try:
                    sftp.remove(p_clean)
                except Exception:
                    pass
            raise

    def upload_backup_set(
        self,
        backup_id: str,
        backup_dir: Path,
        manifest: BackupManifest,
        *,
        sftp: SFTPClientProtocol | None = None,
    ) -> SFTPUploadResult:
        """Upload a complete backup set (.enc and .meta.json) with retries and integrity checks."""
        active_sftp = sftp or self.sftp_client
        if active_sftp is None:
            raise SFTPUploadError("No active SFTP client provided or configured")

        enc_path = backup_dir / f"{backup_id}.enc"
        meta_path = backup_dir / f"{backup_id}.meta.json"

        if not enc_path.exists() or not meta_path.exists():
            raise FileNotFoundError(f"Local backup set for {backup_id} is incomplete in {backup_dir}")

        # Compute local SHA-256 of .meta.json for remote verification
        with open(meta_path, "rb") as f:
            meta_sha256 = hashlib.sha256(f.read()).hexdigest()

        attempt = 0
        last_exc: Exception | None = None

        while attempt <= self.max_retries:
            attempt += 1
            try:
                canonical_root = self.validate_and_resolve_root(active_sftp)

                # 1. Upload ciphertext .enc
                logger.info("Uploading %s.enc to SFTP offsite (attempt %d/%d)", backup_id, attempt, self.max_retries + 1)
                checksum_method = self._upload_single_file(
                    active_sftp,
                    canonical_root,
                    enc_path,
                    f"{backup_id}.enc",
                    manifest.ciphertext_sha256,
                )

                # 2. Upload metadata .meta.json (commits the backup set on remote)
                logger.info("Uploading %s.meta.json to SFTP offsite", backup_id)
                self._upload_single_file(
                    active_sftp,
                    canonical_root,
                    meta_path,
                    f"{backup_id}.meta.json",
                    meta_sha256,
                )

                from datetime import datetime, timezone

                completed_at = datetime.now(timezone.utc).isoformat()
                logger.info("Successfully uploaded and verified backup set %s to SFTP", backup_id)
                return SFTPUploadResult(
                    backup_id=backup_id,
                    remote_enc_path=posixpath.join(canonical_root, f"{backup_id}.enc"),
                    remote_meta_path=posixpath.join(canonical_root, f"{backup_id}.meta.json"),
                    ciphertext_bytes=enc_path.stat().st_size,
                    ciphertext_sha256=manifest.ciphertext_sha256,
                    checksum_method=checksum_method,
                    completed_at_utc=completed_at,
                )

            except (SymlinkSecurityError, UnverifiedRemoteStorageError, RemotePathTraversalError):
                # Security and permission violations fail immediately without retry
                raise
            except Exception as exc:
                last_exc = exc
                clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                logger.warning(
                    "SFTP upload attempt %d failed for %s: %s",
                    attempt,
                    backup_id,
                    clean_err,
                )
                if attempt <= self.max_retries:
                    backoff = self.retry_backoff_base_sec * (3 ** (attempt - 1))
                    time.sleep(backoff)

        raise SFTPUploadError(
            f"Failed to upload backup set {backup_id} after {attempt} attempts: {last_exc}"
        ) from last_exc
