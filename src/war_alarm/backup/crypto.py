"""Cryptographic streaming engine for T09 database backups.

Implements AES-256-GCM chunked streaming authenticated encryption with:
- Strict 66-byte fixed file header layout
- Strict 75-byte Additional Authenticated Data (AAD) binding per chunk
- HKDF-SHA256 file-unique key derivation
- Monotonic per-chunk nonces preventing reuse under any single derived key
- Conservative chunk invocation limits (default 2^20 chunks, max 2^24)
- Concurrent plaintext and ciphertext SHA-256 streaming hash computation
- Zero unverified plaintext exposure prior to NIST GCM authentication tag verification
- Keyring manager with OS keyring integration and collision rejection
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import struct
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC: bytes = b"WARALARM_BKUP_V1"  # 16 bytes
FORMAT_VERSION_V1: int = 1  # 2 bytes uint16
HEADER_SIZE: int = 66  # 16 + 2 + 8 + 32 + 8
AAD_SIZE: int = 75  # 66 + 4 + 4 + 1
TAG_SIZE: int = 16  # NIST SP 800-38D GCM tag length
DEFAULT_CHUNK_SIZE: int = 64 * 1024  # 64 KiB
# 2^20 chunks = 1,048,576 chunks (64 GiB): Project default operational policy limit
MAX_CHUNKS_PER_BACKUP: int = 2**20
# 2^24 chunks = 16,777,216 chunks (1 TiB): Implementation safety ceiling for resource defense (not NIST standard limit)
CONFIGURED_CHUNK_CEILING: int = 2**24
HARD_CHUNK_CEILING: int = CONFIGURED_CHUNK_CEILING  # Backward-compatibility alias
HKDF_INFO: bytes = b"war-alarm-backup-aes256gcm-v1"
MAX_KEYRING_FILE_SIZE: int = 1024 * 1024  # 1 MiB maximum size for keyring JSON files
MAX_KEYRING_KEYS: int = 1000  # Maximum number of key mappings allowed in keyring JSON


class BackupCryptoError(Exception):
    """Base exception for all backup cryptographic operations."""


class InsecureKeyringPermissionError(BackupCryptoError):
    """Raised when a keyring configuration file has insecure permissions (e.g. group/other readable)."""


class KeyringCollisionError(BackupCryptoError):
    """Raised when two distinct keys yield the same key_id in a keyring."""


class KeyNotFoundError(BackupCryptoError):
    """Raised when a required key_id is not found in the keyring."""


class ChunkLimitExceededError(BackupCryptoError):
    """Raised when the number of chunks reaches the conservative invocation ceiling."""


class BackupTruncatedError(BackupCryptoError):
    """Raised when a stream ends before receiving the terminal is_last=1 chunk."""


class BackupDecryptionError(BackupCryptoError):
    """Raised when decryption fails due to tag mismatch, corrupt framing, or tampering."""


def compute_key_id(master_key: bytes) -> bytes:
    """Compute the 8-byte key identifier from a 32-byte master key."""
    if len(master_key) != 32:
        raise ValueError(f"Master key must be strictly 32 bytes (got {len(master_key)})")
    return hashlib.sha256(master_key).digest()[:8]


class KeyringManager:
    """Manages primary and historical master keys for backup encryption and recovery."""

    def __init__(
        self,
        primary_key: bytes | None = None,
        keyring_dict: dict[str, bytes] | None = None,
        use_os_keyring: bool = True,
        service_name: str = "war_alarm_backup",
    ) -> None:
        self._keys: dict[bytes, bytes] = {}
        self._primary_key_id: bytes | None = None
        self._use_os_keyring = use_os_keyring
        self._service_name = service_name

        if primary_key is not None:
            self.register_key(primary_key, is_primary=True)

        if keyring_dict:
            for key_id_hex, key_bytes in keyring_dict.items():
                self.register_key(key_bytes, expected_key_id_hex=key_id_hex)

    def register_key(
        self,
        master_key: bytes,
        *,
        is_primary: bool = False,
        expected_key_id_hex: str | None = None,
    ) -> bytes:
        """Register a 32-byte master key and return its 8-byte key_id."""
        if len(master_key) != 32:
            raise ValueError(f"Master key must be strictly 32 bytes (got {len(master_key)})")

        key_id = compute_key_id(master_key)
        key_id_hex = key_id.hex()

        if expected_key_id_hex is not None and key_id_hex != expected_key_id_hex.lower():
            raise ValueError(
                f"Master key key_id mismatch: expected {expected_key_id_hex}, computed {key_id_hex}"
            )

        if key_id in self._keys and self._keys[key_id] != master_key:
            raise KeyringCollisionError(
                f"Key collision detected: key_id {key_id_hex} already mapped to a different key"
            )

        self._keys[key_id] = master_key
        if is_primary or self._primary_key_id is None:
            self._primary_key_id = key_id

        return key_id

    @property
    def primary_key(self) -> tuple[bytes, bytes]:
        """Return (primary_key_id, primary_master_key)."""
        if self._primary_key_id is None or self._primary_key_id not in self._keys:
            raise KeyNotFoundError("No primary master key registered in keyring")
        return self._primary_key_id, self._keys[self._primary_key_id]

    def get_key(self, key_id: bytes) -> bytes:
        """Retrieve master key by its 8-byte key_id."""
        if key_id in self._keys:
            return self._keys[key_id]

        if self._use_os_keyring:
            try:
                import keyring

                key_b64 = keyring.get_password(self._service_name, key_id.hex())
                if key_b64:
                    raw = base64.b64decode(key_b64)
                    if len(raw) == 32 and compute_key_id(raw) == key_id:
                        self._keys[key_id] = raw
                        return raw
            except Exception:
                pass

        raise KeyNotFoundError(f"Key ID {key_id.hex()} not found in keyring")

    @classmethod
    def from_env_or_config(
        cls,
        master_key_raw: str | bytes | None = None,
        keyring_json_raw: str | None = None,
        keyring_file_path: Path | str | None = None,
        use_os_keyring: bool = True,
    ) -> KeyringManager:
        """Construct KeyringManager following resolution priorities:

        Priority 1: master_key_raw (primary key for active encryption)
        Priority 2: keyring_file_path / keyring_json_raw (historical key mappings)
        Priority 3: OS Keyring (service 'war_alarm_backup')
        """
        primary_key: bytes | None = None
        if master_key_raw:
            if isinstance(master_key_raw, bytes):
                primary_key = master_key_raw
            elif len(master_key_raw) == 64:  # Hex
                primary_key = bytes.fromhex(master_key_raw)
            else:  # Base64
                primary_key = base64.b64decode(master_key_raw)

        keyring_content = keyring_json_raw

        # Support file path directly or via @filename syntax
        target_path: Path | None = None
        if keyring_file_path:
            target_path = Path(keyring_file_path)
        elif keyring_json_raw and keyring_json_raw.startswith("@"):
            target_path = Path(keyring_json_raw[1:].strip())
        elif keyring_json_raw and os.path.exists(keyring_json_raw):
            target_path = Path(keyring_json_raw)

        if target_path is not None:
            # 1. Defend against symlinks upfront
            if os.path.islink(target_path):
                raise InsecureKeyringPermissionError(
                    f"Symlinks are strictly forbidden for keyring file (fail-closed): {target_path}"
                )

            # 2. Defend against TOCTOU race: open with O_NOFOLLOW | O_CLOEXEC
            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                fd = os.open(str(target_path), open_flags)
            except OSError as err:
                if os.path.islink(target_path):
                    raise InsecureKeyringPermissionError(
                        f"Symlinks are strictly forbidden for keyring file: {target_path}"
                    ) from err
                raise

            try:
                # 3. Inspect opened file descriptor atomically
                st = os.fstat(fd)

                # Type check: regular file only
                if not stat.S_ISREG(st.st_mode):
                    raise InsecureKeyringPermissionError(
                        f"Keyring file {target_path} is not a regular file (mode: {oct(st.st_mode)})"
                    )

                # Ownership check: current process UID only
                if hasattr(os, "getuid") and st.st_uid != os.getuid():
                    raise InsecureKeyringPermissionError(
                        f"Keyring file {target_path} UID {st.st_uid} does not match current process UID {os.getuid()}"
                    )

                # Permission check: strictly 0600 or 0400 (fail-closed)
                file_mode = st.st_mode & 0o7777
                if file_mode not in (0o600, 0o400):
                    raise InsecureKeyringPermissionError(
                        f"Insecure permissions on keyring file {target_path}: "
                        f"mode {oct(file_mode)} permits group/other access or special bits; strictly 0600 or 0400 required (fail-closed)"
                    )

                # Size check: bounded to 1 MiB
                if st.st_size > MAX_KEYRING_FILE_SIZE:
                    raise InsecureKeyringPermissionError(
                        f"Keyring file {target_path} exceeds maximum permitted size of {MAX_KEYRING_FILE_SIZE} bytes (got {st.st_size} bytes)"
                    )

                # 4. Safe read through file descriptor
                with open(fd, "r", encoding="utf-8", closefd=True) as f:
                    fd = -1  # Transferred ownership to Python file object
                    keyring_content = f.read(MAX_KEYRING_FILE_SIZE + 1)

                if len(keyring_content) > MAX_KEYRING_FILE_SIZE:
                    raise InsecureKeyringPermissionError(
                        f"Keyring file {target_path} read length exceeds maximum permitted size of {MAX_KEYRING_FILE_SIZE} bytes"
                    )
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        keyring_dict: dict[str, bytes] = {}
        if keyring_content:
            try:
                parsed = json.loads(keyring_content)
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Keyring JSON must be a dictionary mapping key_id to key bytes, got {type(parsed).__name__}"
                    )
                if len(parsed) > MAX_KEYRING_KEYS:
                    raise ValueError(
                        f"Keyring JSON exceeds maximum allowed keys ({MAX_KEYRING_KEYS}, got {len(parsed)})"
                    )
                for k, v in parsed.items():
                    if not isinstance(k, str) or len(k) != 16 or not all(c in "0123456789abcdefABCDEF" for c in k):
                        raise ValueError(
                            f"Keyring entry key {k!r} must be a 16-character hexadecimal string"
                        )
                    if not isinstance(v, str):
                        raise ValueError(
                            f"Keyring entry value for key {k} must be a hex or base64 encoded string"
                        )
                    if len(v) == 64:
                        raw = bytes.fromhex(v)
                    else:
                        raw = base64.b64decode(v)

                    if len(raw) != 32:
                        raise ValueError(
                            f"Keyring master key for key {k} must be strictly 32 bytes (got {len(raw)})"
                        )
                    computed = compute_key_id(raw).hex()
                    if computed.lower() != k.lower():
                        raise ValueError(
                            f"Keyring entry {k} key_id mismatch: computed {computed}, specified {k}"
                        )
                    keyring_dict[k.lower()] = raw
            except Exception as exc:
                if isinstance(exc, InsecureKeyringPermissionError):
                    raise
                raise ValueError(f"Failed to parse backup keyring JSON: {exc}") from exc

        return cls(
            primary_key=primary_key,
            keyring_dict=keyring_dict,
            use_os_keyring=use_os_keyring,
        )


def _derive_file_key(master_key: bytes, salt: bytes) -> bytes:
    """Derive 32-byte AES-GCM file key from master key and 32-byte salt using HKDF-SHA256."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=HKDF_INFO,
    )
    return hkdf.derive(master_key)


def _build_nonce(base_nonce: bytes, chunk_index: int) -> bytes:
    """Build 12-byte GCM nonce: 8-byte base_nonce + 4-byte big-endian chunk index."""
    if len(base_nonce) != 8:
        raise ValueError(f"Base nonce must be 8 bytes (got {len(base_nonce)})")
    if not (0 <= chunk_index <= 0xFFFFFFFF):
        raise ValueError(f"Chunk index out of uint32 bounds: {chunk_index}")
    return base_nonce + struct.pack(">I", chunk_index)


def _build_aad(header: bytes, payload_len: int, chunk_index: int, is_last: bool) -> bytes:
    """Build 75-byte Additional Authenticated Data for chunk verification."""
    if len(header) != HEADER_SIZE:
        raise ValueError(f"Header must be {HEADER_SIZE} bytes (got {len(header)})")
    return (
        header
        + struct.pack(">I", payload_len)
        + struct.pack(">I", chunk_index)
        + (b"\x01" if is_last else b"\x00")
    )


def encrypt_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    master_key: bytes,
    key_id: bytes | None = None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_chunks: int = MAX_CHUNKS_PER_BACKUP,
) -> tuple[str, str, int, int]:
    """Encrypt in_stream into out_stream using chunked AES-256-GCM.

    Returns:
        tuple[plaintext_sha256_hex, ciphertext_sha256_hex, plaintext_bytes, ciphertext_bytes]
    """
    if len(master_key) != 32:
        raise ValueError("Master key must be strictly 32 bytes")
    if key_id is None:
        key_id = compute_key_id(master_key)
    elif len(key_id) != 8:
        raise ValueError(f"Key ID must be strictly 8 bytes (got {len(key_id)})")

    effective_max_chunks = min(max_chunks, HARD_CHUNK_CEILING)

    salt = secrets.token_bytes(32)
    base_nonce = secrets.token_bytes(8)
    file_key = _derive_file_key(master_key, salt)
    aesgcm = AESGCM(file_key)

    header = (
        MAGIC
        + struct.pack(">H", FORMAT_VERSION_V1)
        + key_id
        + salt
        + base_nonce
    )
    assert len(header) == HEADER_SIZE

    pt_hasher = hashlib.sha256()
    ct_hasher = hashlib.sha256()

    out_stream.write(header)
    ct_hasher.update(header)
    ciphertext_bytes_written = len(header)
    plaintext_bytes_read = 0

    chunk_index = 0
    while True:
        if chunk_index >= effective_max_chunks:
            raise ChunkLimitExceededError(
                f"Backup stream exceeded conservative chunk limit of {effective_max_chunks} chunks ({chunk_size * effective_max_chunks} bytes)"
            )

        chunk_data = in_stream.read(chunk_size)
        if not chunk_data:
            # If 0-byte input or previous chunk reached exact EOF
            is_last = True
            payload_len = 0
        else:
            pt_hasher.update(chunk_data)
            plaintext_bytes_read += len(chunk_data)
            peek = in_stream.read(1)
            if not peek:
                is_last = True
            else:
                is_last = False
                in_stream.seek(-1, 1)  # Rewind peek byte
            payload_len = len(chunk_data)

        nonce = _build_nonce(base_nonce, chunk_index)
        aad = _build_aad(header, payload_len, chunk_index, is_last)
        encrypted_full = aesgcm.encrypt(nonce, chunk_data, aad)
        ciphertext = encrypted_full[:-TAG_SIZE]
        tag = encrypted_full[-TAG_SIZE:]
        assert len(tag) == TAG_SIZE

        wire_frame = (
            struct.pack(">I", payload_len)
            + (b"\x01" if is_last else b"\x00")
            + ciphertext
            + tag
        )
        out_stream.write(wire_frame)
        ct_hasher.update(wire_frame)
        ciphertext_bytes_written += len(wire_frame)

        chunk_index += 1
        if is_last:
            break

    return (
        pt_hasher.hexdigest(),
        ct_hasher.hexdigest(),
        plaintext_bytes_read,
        ciphertext_bytes_written,
    )


def decrypt_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    keyring_manager: KeyringManager,
    *,
    max_chunk_size: int = DEFAULT_CHUNK_SIZE * 2,
    max_chunks: int = HARD_CHUNK_CEILING,
) -> tuple[str, str, int, int]:
    """Decrypt in_stream into out_stream using chunked AES-256-GCM.

    Zero Unverified Plaintext Guarantee:
    Verifies the 16-byte NIST GCM tag and 75-byte AAD BEFORE writing plaintext to out_stream.

    Returns:
        tuple[plaintext_sha256_hex, ciphertext_sha256_hex, plaintext_bytes, ciphertext_bytes]
    """
    header = in_stream.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE:
        raise BackupTruncatedError(f"File truncated in header: expected {HEADER_SIZE} bytes, got {len(header)}")

    ct_hasher = hashlib.sha256()
    ct_hasher.update(header)
    ciphertext_bytes_read = len(header)
    plaintext_bytes_written = 0
    pt_hasher = hashlib.sha256()

    magic = header[:16]
    if magic != MAGIC:
        raise BackupDecryptionError(f"Invalid magic bytes in backup header: {magic!r}")

    format_ver = struct.unpack(">H", header[16:18])[0]
    if format_ver != FORMAT_VERSION_V1:
        raise BackupDecryptionError(f"Unsupported backup format version: {format_ver}")

    key_id = header[18:26]
    salt = header[26:58]
    base_nonce = header[58:66]

    master_key = keyring_manager.get_key(key_id)
    file_key = _derive_file_key(master_key, salt)
    aesgcm = AESGCM(file_key)

    chunk_index = 0
    saw_last = False

    while True:
        if chunk_index >= max_chunks:
            raise ChunkLimitExceededError(f"Decryption stream exceeded chunk limit of {max_chunks} chunks")

        frame_header = in_stream.read(5)
        if not frame_header:
            if not saw_last:
                raise BackupTruncatedError("Stream ended prematurely before terminal chunk was reached")
            break

        if len(frame_header) < 5:
            raise BackupTruncatedError(f"Truncated frame header: expected 5 bytes, got {len(frame_header)}")

        ct_hasher.update(frame_header)
        ciphertext_bytes_read += 5

        payload_len, is_last_byte = struct.unpack(">IB", frame_header)
        is_last = (is_last_byte == 1)

        if payload_len > max_chunk_size:
            raise BackupDecryptionError(
                f"Chunk payload length {payload_len} exceeds max allowed {max_chunk_size}"
            )

        encrypted_wire = in_stream.read(payload_len + TAG_SIZE)
        if len(encrypted_wire) != payload_len + TAG_SIZE:
            raise BackupTruncatedError(
                f"Truncated chunk payload: expected {payload_len + TAG_SIZE} bytes, got {len(encrypted_wire)}"
            )

        ct_hasher.update(encrypted_wire)
        ciphertext_bytes_read += len(encrypted_wire)

        ciphertext = encrypted_wire[:payload_len]
        tag = encrypted_wire[payload_len:]

        nonce = _build_nonce(base_nonce, chunk_index)
        aad = _build_aad(header, payload_len, chunk_index, is_last)

        # AESGCM decrypt requires ciphertext + tag concatenated
        try:
            plaintext = aesgcm.decrypt(nonce, ciphertext + tag, aad)
        except InvalidTag as exc:
            raise BackupDecryptionError(
                f"AES-GCM authentication tag verification failed on chunk {chunk_index} (data tampered or reordered)"
            ) from exc

        if plaintext:
            out_stream.write(plaintext)
            pt_hasher.update(plaintext)
            plaintext_bytes_written += len(plaintext)

        chunk_index += 1
        if is_last:
            saw_last = True

    return (
        pt_hasher.hexdigest(),
        ct_hasher.hexdigest(),
        plaintext_bytes_written,
        ciphertext_bytes_read,
    )
