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

from collections.abc import Iterator
from contextlib import contextmanager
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

try:
    import paramiko
except ImportError:  # pragma: no cover - optional in offline minimal venv
    paramiko = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


FORBIDDEN_SHELL_CHARS = frozenset(";`$&|*?~<>^()[]{}\\\'\"\n\r")
STRICT_BACKUP_ID_RE = re.compile(r"^war_alarm_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$")
DEFAULT_MAX_DISK_USAGE_PCT = 80.0
DEFAULT_MIN_FREE_MARGIN_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_SET_BYTES = int(1.5 * 1024 * 1024 * 1024)


class SFTPUploadError(Exception):
    """Base exception for SFTP backup upload and fetch operations."""


class SymlinkSecurityError(SFTPUploadError):
    """Raised when a symlink is detected anywhere along the remote path hierarchy."""


class UnverifiedRemoteStorageError(SFTPUploadError):
    """Raised when remote directory/file permissions or ownership cannot be verified."""


class RemoteChecksumMismatchError(SFTPUploadError):
    """Raised when remote backup checksum does not match local manifest."""


class RemotePathTraversalError(SFTPUploadError):
    """Raised when path traversal or non-leaf file manipulation is detected."""


class RemoteCapacityError(SFTPUploadError):
    """Raised when backup set size or remote /incoming filesystem capacity fails safety limits."""


class RemoteHostKeyError(SFTPUploadError):
    """Raised when known_hosts verification cannot be enforced strictly."""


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


@dataclass(frozen=True)
class SFTPFetchResult:
    """Summary of a verified SFTP restore fetch from remote /restore."""

    backup_id: str
    remote_enc_path: str
    remote_meta_path: str
    local_enc_path: Path
    local_meta_path: Path
    ciphertext_bytes: int
    ciphertext_sha256: str
    completed_at_utc: str


@contextmanager
def open_paramiko_sftp_client(
    *,
    host: str | None,
    port: int = 22,
    username: str | None,
    password: str | None = None,
    key_path: Path | None = None,
    known_hosts_path: Path | None,
    timeout_sec: float = 15.0,
) -> Iterator[SFTPClientProtocol]:
    """Open an authenticated Paramiko SFTP session enforcing fail-closed RejectPolicy."""
    if paramiko is None:
        raise SFTPUploadError("paramiko package is required to establish real SFTP connections")

    if not host or not host.strip():
        raise SFTPUploadError("SFTP host is not configured")
    if not username or not username.strip():
        raise SFTPUploadError("SFTP username is not configured")

    if known_hosts_path is None:
        raise RemoteHostKeyError("SFTP known_hosts_path must be configured (fail-closed)")

    kh_path = Path(known_hosts_path)
    try:
        kh_stat = os.lstat(kh_path)
    except FileNotFoundError as exc:
        raise RemoteHostKeyError(f"SFTP known_hosts file does not exist: {kh_path}") from exc
    if stat.S_ISLNK(kh_stat.st_mode) or not stat.S_ISREG(kh_stat.st_mode):
        raise RemoteHostKeyError(f"SFTP known_hosts path must be a regular non-symlink file: {kh_path}")

    if key_path is None and not password:
        raise SFTPUploadError("Either SFTP key_path or password must be configured")

    key_filename: str | None = None
    if key_path is not None:
        kp = Path(key_path)
        if not kp.exists() or kp.is_symlink() or not kp.is_file():
            raise SFTPUploadError(f"SFTP private key path must be an existing regular file: {kp}")
        key_filename = str(kp)

    ssh_client = paramiko.SSHClient()
    ssh_client.set_missing_host_key_policy(paramiko.RejectPolicy())
    ssh_client.load_host_keys(str(kh_path))
    host_keys = ssh_client.get_host_keys()
    if len(host_keys) == 0:
        raise RemoteHostKeyError(f"SFTP known_hosts file contains zero trusted host keys: {kh_path}")

    sftp = None
    try:
        ssh_client.connect(
            hostname=host.strip(),
            port=int(port),
            username=username.strip(),
            password=password,
            key_filename=key_filename,
            timeout=timeout_sec,
            banner_timeout=timeout_sec,
            auth_timeout=timeout_sec,
            look_for_keys=False,
            allow_agent=False,
        )
        sftp = ssh_client.open_sftp()
        yield sftp
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        try:
            ssh_client.close()
        except Exception:
            pass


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
        max_disk_usage_pct: float = DEFAULT_MAX_DISK_USAGE_PCT,
        min_free_margin_bytes: int = DEFAULT_MIN_FREE_MARGIN_BYTES,
        max_set_bytes: int = DEFAULT_MAX_SET_BYTES,
        require_capacity_check: bool = False,
    ) -> None:
        self.remote_root = posixpath.normpath(remote_root.strip())
        if not self.remote_root.startswith("/"):
            raise RemotePathTraversalError(f"Remote root must be an absolute path: {remote_root}")

        self.expected_uid = expected_uid
        self.sftp_client = sftp_client
        self.ssh_client = ssh_client
        self.max_retries = max(0, max_retries)
        self.retry_backoff_base_sec = max(0.1, retry_backoff_base_sec)
        self.max_disk_usage_pct = float(max_disk_usage_pct)
        self.min_free_margin_bytes = int(min_free_margin_bytes)
        self.max_set_bytes = int(max_set_bytes)
        self.require_capacity_check = bool(require_capacity_check)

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

    def check_remote_capacity(
        self,
        sftp: SFTPClientProtocol,
        canonical_root: str,
        set_size_bytes: int,
    ) -> None:
        """Enforce single backup set ceiling and remote volume free capacity limits via statvfs."""
        if set_size_bytes > self.max_set_bytes:
            raise RemoteCapacityError(
                f"Backup set size {set_size_bytes} bytes exceeds max limit {self.max_set_bytes} bytes"
            )

        statvfs_fn = getattr(sftp, "statvfs", None)
        if not callable(statvfs_fn):
            if self.require_capacity_check:
                raise RemoteCapacityError(
                    f"SFTP client does not support statvfs for remote path {canonical_root} (fail-closed)"
                )
            return

        try:
            vfs = statvfs_fn(canonical_root)
        except Exception as exc:
            raise RemoteCapacityError(
                f"Failed to query statvfs on remote path {canonical_root}: {exc}"
            ) from exc

        block_size = int(getattr(vfs, "f_frsize", 0) or getattr(vfs, "f_bsize", 0) or 0)
        total_blocks = int(getattr(vfs, "f_blocks", 0) or 0)
        avail_blocks = int(getattr(vfs, "f_bavail", 0) or 0)
        if block_size <= 0 or total_blocks <= 0:
            raise RemoteCapacityError(
                f"Invalid statvfs metrics on {canonical_root}: block_size={block_size}, f_blocks={total_blocks}"
            )

        avail_bytes = avail_blocks * block_size
        used_pct = ((total_blocks - avail_blocks) / total_blocks) * 100.0
        required_avail = int(set_size_bytes) + self.min_free_margin_bytes

        if used_pct > self.max_disk_usage_pct:
            raise RemoteCapacityError(
                f"Remote volume {canonical_root} usage {used_pct:.2f}% exceeds limit {self.max_disk_usage_pct:.2f}%"
            )

        if avail_bytes < required_avail:
            raise RemoteCapacityError(
                f"Insufficient space on remote volume {canonical_root}: "
                f"available={avail_bytes} bytes < required={required_avail} bytes "
                f"(set={set_size_bytes} + margin={self.min_free_margin_bytes})"
            )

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

        total_set_bytes = enc_path.stat().st_size + meta_path.stat().st_size
        if total_set_bytes > self.max_set_bytes:
            raise RemoteCapacityError(
                f"Backup set {backup_id} size {total_set_bytes} bytes exceeds max limit {self.max_set_bytes} bytes"
            )

        # Compute local SHA-256 of .meta.json for remote verification
        with open(meta_path, "rb") as f:
            meta_sha256 = hashlib.sha256(f.read()).hexdigest()

        attempt = 0
        last_exc: Exception | None = None

        while attempt <= self.max_retries:
            attempt += 1
            try:
                canonical_root = self.validate_and_resolve_root(active_sftp)
                self.check_remote_capacity(active_sftp, canonical_root, total_set_bytes)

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

            except (
                SymlinkSecurityError,
                UnverifiedRemoteStorageError,
                RemotePathTraversalError,
                RemoteCapacityError,
            ):
                # Security, permission, and capacity violations fail immediately without retry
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

    def validate_readable_root(self, sftp: SFTPClientProtocol) -> str:
        """Traverse remote restore directory, reject symlinks, and verify read-only/private perms."""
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
                    f"Remote restore path component does not exist: {prefix}"
                ) from err
            except Exception as err:
                raise UnverifiedRemoteStorageError(
                    f"Failed to lstat remote restore path component {prefix}: {err}"
                ) from err

            if stat.S_ISLNK(st.st_mode):
                raise SymlinkSecurityError(
                    f"Symlink detected in remote restore hierarchy: {prefix}"
                )

        try:
            canonical_root = sftp.normalize(self.remote_root)
        except Exception:
            canonical_root = self.remote_root
        canonical_root = posixpath.normpath(canonical_root)

        st_root = sftp.lstat(canonical_root)
        if stat.S_ISLNK(st_root.st_mode):
            raise SymlinkSecurityError(f"Canonical remote restore root is a symlink: {canonical_root}")
        if not stat.S_ISDIR(st_root.st_mode):
            raise UnverifiedRemoteStorageError(f"Remote restore root is not a directory: {canonical_root}")

        mode_masked = st_root.st_mode & 0o7777
        # Allow strict 0550 (root:waralarm-backup) or 0500/0700/0750 without group-write or world bits.
        if (mode_masked & 0o027) != 0:
            raise UnverifiedRemoteStorageError(
                f"Remote restore root {canonical_root} has overly permissive mode {oct(mode_masked)}"
            )
        if self.expected_uid is not None and st_root.st_uid not in (0, self.expected_uid):
            raise UnverifiedRemoteStorageError(
                f"Remote restore root {canonical_root} UID {st_root.st_uid} is not root (0) or expected UID {self.expected_uid}"
            )
        return canonical_root

    def fetch_backup_set(
        self,
        backup_id: str,
        backup_dir: Path,
        *,
        sftp: SFTPClientProtocol | None = None,
    ) -> SFTPFetchResult:
        """Download and SHA-256-verify a staged backup set from SFTP /restore."""
        if not STRICT_BACKUP_ID_RE.fullmatch(backup_id):
            raise RemotePathTraversalError(
                f"backup_id {backup_id!r} violates strict pattern {STRICT_BACKUP_ID_RE.pattern}"
            )

        active_sftp = sftp or self.sftp_client
        if active_sftp is None:
            raise SFTPUploadError("No active SFTP client provided or configured")

        canonical_root = self.validate_readable_root(active_sftp)

        enc_leaf = f"{backup_id}.enc"
        meta_leaf = f"{backup_id}.meta.json"
        remote_enc_path = posixpath.join(canonical_root, enc_leaf)
        remote_meta_path = posixpath.join(canonical_root, meta_leaf)

        for label, rpath in (("meta", remote_meta_path), ("enc", remote_enc_path)):
            st_item = active_sftp.lstat(rpath)
            if stat.S_ISLNK(st_item.st_mode):
                raise SymlinkSecurityError(f"Remote {label} file is a symlink: {rpath}")
            if not stat.S_ISREG(st_item.st_mode):
                raise UnverifiedRemoteStorageError(f"Remote {label} path is not a regular file: {rpath}")
            if (st_item.st_mode & 0o027) != 0:
                raise UnverifiedRemoteStorageError(
                    f"Remote {label} file {rpath} has unsafe permissions {oct(st_item.st_mode & 0o7777)}"
                )
            if label == "enc":
                remote_enc_size = int(st_item.st_size)

        backup_dir = Path(backup_dir).resolve()
        backup_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(8)
        tmp_meta = backup_dir / f".fetch_{meta_leaf}.tmp_{token}"
        tmp_enc = backup_dir / f".fetch_{enc_leaf}.tmp_{token}"
        final_meta = backup_dir / meta_leaf
        final_enc = backup_dir / enc_leaf

        try:
            active_sftp.get(remote_meta_path, str(tmp_meta))
            os.chmod(tmp_meta, 0o600)

            import json as _json

            with open(tmp_meta, "r", encoding="utf-8") as f:
                manifest = BackupManifest(**_json.load(f))

            if manifest.backup_id != backup_id:
                raise RemoteChecksumMismatchError(
                    f"Manifest backup_id {manifest.backup_id!r} does not match requested {backup_id!r}"
                )

            active_sftp.get(remote_enc_path, str(tmp_enc))
            os.chmod(tmp_enc, 0o600)

            actual_size = tmp_enc.stat().st_size
            if actual_size != remote_enc_size:
                raise RemoteChecksumMismatchError(
                    f"Downloaded .enc size mismatch for {backup_id}: local={actual_size}, remote={remote_enc_size}"
                )

            with open(tmp_enc, "rb") as f:
                actual_sha256 = hashlib.file_digest(f, "sha256").hexdigest().lower()

            expected_sha256 = manifest.ciphertext_sha256.lower().strip()
            if actual_sha256 != expected_sha256:
                raise RemoteChecksumMismatchError(
                    f"Downloaded .enc SHA-256 mismatch for {backup_id}: "
                    f"expected {expected_sha256}, got {actual_sha256}"
                )

            os.replace(tmp_enc, final_enc)
            os.replace(tmp_meta, final_meta)

            from datetime import datetime, timezone

            completed_at = datetime.now(timezone.utc).isoformat()
            return SFTPFetchResult(
                backup_id=backup_id,
                remote_enc_path=remote_enc_path,
                remote_meta_path=remote_meta_path,
                local_enc_path=final_enc,
                local_meta_path=final_meta,
                ciphertext_bytes=actual_size,
                ciphertext_sha256=expected_sha256,
                completed_at_utc=completed_at,
            )
        except Exception:
            for p_tmp in (tmp_meta, tmp_enc):
                try:
                    if p_tmp.exists():
                        p_tmp.unlink()
                except Exception:
                    pass
            raise
