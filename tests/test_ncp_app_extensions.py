"""Tests for Stage 3 NCP application extensions: Redis L2 cache, /metrics, Paramiko SFTP & fetch-sftp."""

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
from types import SimpleNamespace
from unittest.mock import MagicMock

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.api.cache import build_map_incidents_cache_key
from war_alarm.backup.crypto import compute_key_id
from war_alarm.backup.dumper import BackupManifest, generate_backup_id
from war_alarm.backup.restorer import DrillVerificationReport
from war_alarm.backup.retention import RetentionManager
from war_alarm.backup.service import BackupService
from war_alarm.backup.sftp import (
    STRICT_BACKUP_ID_RE,
    RemoteCapacityError,
    RemoteChecksumMismatchError,
    RemoteHostKeyError,
    RemotePathTraversalError,
    SFTPOffsiteUploader,
    SymlinkSecurityError,
    UnverifiedRemoteStorageError,
    open_paramiko_sftp_client,
)
from war_alarm.cli import main as cli_main
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.domain.enums import (
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now


@pytest.fixture
def sqlite_engine_and_factory():
    modified_cols = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


class _FakeRedis:
    def __init__(self, *, fail_get: bool = False, fail_set: bool = False) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, int | None]] = []
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.closed = False

    def get(self, key: str) -> str | None:
        self.get_calls.append(key)
        if self.fail_get:
            raise TimeoutError("redis connect timeout 0.5s")
        item = self.store.get(key)
        return item[0] if item is not None else None

    def set(self, key: str, value: str, *, ex: int | None = None) -> None:
        self.set_calls.append((key, ex))
        if self.fail_set:
            raise TimeoutError("redis write timeout 0.5s")
        self.store[key] = (value, ex)

    def close(self) -> None:
        self.closed = True


def _seed_sample_map_incident(session_factory) -> None:
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="kr-test-feed",
            name="KR Official Feed",
            url="https://www.korea.kr/rss/test",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)
        rec = SourceRecord(
            source_id="kr-test-feed",
            external_id="TEST-001",
            url="https://www.korea.kr/briefing/test-001",
            title="Test Military Readiness Drill near Pyeongtaek",
            body_or_summary="Official military readiness exercise at Osan/Pyeongtaek sector.",
            published_at=now - timedelta(hours=1),
            observed_at=now - timedelta(hours=1),
            dedupe_key="dedupe-kr-test-001",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(rec)
        session.flush()
        inc = Incident(
            representative_title="USFK Statement on DPRK Missile Launch at Osan",
            summary="Official military readiness exercise at Osan Air Base sector.",
            incident_type="missile",
            region="경기",
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        session.add(inc)
        session.flush()
        session.add(
            IncidentSource(
                incident_id=inc.id,
                source_record_id=rec.id,
                link_reason="official_statement",
                linked_at=now - timedelta(hours=1),
            )
        )
        session.commit()


def test_build_map_incidents_cache_key_normalizes_all_params() -> None:
    key = build_map_incidents_cache_key(
        days=7,
        severities=[SeverityLevel.HIGH, SeverityLevel.CRITICAL, SeverityLevel.HIGH],
        include_resolved=False,
    )
    assert key == "map:v1:d7:sevcritical,high:res0"

    default_key = build_map_incidents_cache_key(
        days=14,
        severities=[SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION],
        include_resolved=True,
    )
    assert default_key == "map:v1:d14:sevcaution,critical,high:res1"


@pytest.mark.anyio
async def test_map_incidents_redis_cache_aside_and_prometheus_metrics(sqlite_engine_and_factory) -> None:
    engine, raw_factory = sqlite_engine_and_factory
    _seed_sample_map_incident(raw_factory)

    db_session_checkouts = 0

    def counting_factory():
        nonlocal db_session_checkouts
        db_session_checkouts += 1
        return raw_factory()

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        redis_cache_enabled=True,
        redis_url="redis://10.30.2.11:6379/0",
        map_cache_ttl_sec=30,
        redis_socket_connect_timeout_sec=0.5,
        redis_socket_timeout_sec=0.5,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = counting_factory
    fake_redis = _FakeRedis()
    app.state.redis_client = fake_redis

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Cache miss -> queries DB once & writes Redis with 30s TTL
            r1 = await client.get("/api/v1/map/incidents?days=7&severity=high,critical,high&include_resolved=false")
            assert r1.status_code == 200
            assert r1.headers.get("x-redis-cache") == "miss"
            assert r1.json()["count"] == 1
            assert db_session_checkouts == 1
            expected_key = "map:v1:d7:sevcritical,high:res0"
            assert fake_redis.get_calls == [expected_key]
            assert fake_redis.set_calls == [(expected_key, 30)]

            # 2. Cache hit with reordered severities -> identical normalized key, zero DB checkout
            r2 = await client.get("/api/v1/map/incidents?days=7&severity=critical,high")
            assert r2.status_code == 200
            assert r2.headers.get("x-redis-cache") == "hit"
            assert r2.json() == r1.json()
            assert db_session_checkouts == 1

            # 3. Invalid severity still returns HTTP 400 before cache/DB
            r_bad = await client.get("/api/v1/map/incidents?severity=not_a_level")
            assert r_bad.status_code == 400

            # 4. Prometheus /metrics endpoint exposes counters & histograms
            metrics_resp = await client.get("/metrics")
            assert metrics_resp.status_code == 200
            assert "text/plain" in metrics_resp.headers["content-type"]
            body = metrics_resp.text
            assert "war_alarm_http_requests_total" in body
            assert "war_alarm_http_request_duration_seconds_bucket" in body
            assert "war_alarm_map_cache_requests_total" in body
            assert 'outcome="hit"' in body
            assert 'outcome="miss"' in body

    assert fake_redis.closed is True


@pytest.mark.anyio
async def test_map_incidents_redis_fail_open_on_timeout_and_corruption(sqlite_engine_and_factory) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed_sample_map_incident(factory)

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        redis_cache_enabled=True,
        redis_url="redis://10.30.2.11:6379/0",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    broken_redis = _FakeRedis(fail_get=True, fail_set=True)
    app.state.redis_client = broken_redis

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/api/v1/map/incidents")
            assert r1.status_code == 200
            assert r1.headers.get("x-redis-cache") == "error"
            assert r1.json()["count"] == 1

            # Corrupted cached JSON must also fail-open cleanly
            broken_redis.fail_get = False
            broken_redis.fail_set = False
            key = "map:v1:d7:sevcaution,critical,high:res0"
            broken_redis.store[key] = ("{corrupted json", 30)
            r2 = await client.get("/api/v1/map/incidents")
            assert r2.status_code == 200
            assert r2.headers.get("x-redis-cache") == "error"
            assert r2.json()["count"] == 1

            m = await client.get("/metrics")
            assert 'outcome="error"' in m.text


@pytest.mark.anyio
async def test_map_incidents_reports_disabled_cache_header_when_redis_cache_off(sqlite_engine_and_factory) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed_sample_map_incident(factory)

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        redis_cache_enabled=False,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/api/v1/map/incidents")
            assert resp.status_code == 200
            assert resp.headers.get("x-redis-cache") == "disabled"
            assert resp.json()["count"] == 1


def test_generate_backup_id_and_retention_list_compatibility(tmp_path: Path) -> None:
    bid = generate_backup_id()
    assert STRICT_BACKUP_ID_RE.fullmatch(bid), f"Unexpected backup_id format: {bid}"

    now = datetime.now(timezone.utc)
    for idx, sample_id in enumerate((bid, "backup_20261103T000000Z_legacy01")):
        enc_path = tmp_path / f"{sample_id}.enc"
        meta_path = tmp_path / f"{sample_id}.meta.json"
        enc_path.write_bytes(b"cipher" + str(idx).encode())
        meta_path.write_text(
            json.dumps(
                {
                    "backup_id": sample_id,
                    "created_at_utc": (now - timedelta(hours=idx)).isoformat(),
                    "status": "verified",
                }
            ),
            encoding="utf-8",
        )

    mgr = RetentionManager(tmp_path)
    listed = mgr.list_backups()
    ids = [item["backup_id"] for item in listed]
    assert bid in ids
    assert "backup_20261103T000000Z_legacy01" in ids


@dataclass
class _MockRemoteStat:
    st_mode: int
    st_uid: int
    st_size: int


@dataclass
class _MockStatVFS:
    f_frsize: int
    f_blocks: int
    f_bavail: int


class _Stage3MockSFTP:
    def __init__(self, expected_uid: int = 1001, *, used_pct: float = 20.0, total_gb: float = 10.0) -> None:
        self.expected_uid = expected_uid
        self.files: dict[str, bytes] = {}
        self.stats: dict[str, _MockRemoteStat] = {
            "/": _MockRemoteStat(stat.S_IFDIR | 0o0755, 0, 4096),
            "/incoming": _MockRemoteStat(stat.S_IFDIR | 0o0700, expected_uid, 4096),
            "/restore": _MockRemoteStat(stat.S_IFDIR | 0o0550, 0, 4096),
        }
        block_size = 4096
        total_blocks = int((total_gb * (1024 ** 3)) // block_size)
        avail_blocks = int(total_blocks * ((100.0 - used_pct) / 100.0))
        self.vfs = _MockStatVFS(f_frsize=block_size, f_blocks=total_blocks, f_bavail=avail_blocks)

    def lstat(self, path: str) -> _MockRemoteStat:
        norm = posixpath.normpath(path)
        if norm not in self.stats:
            raise FileNotFoundError(norm)
        return self.stats[norm]

    def put(self, localpath: str, remotepath: str) -> None:
        norm = posixpath.normpath(remotepath)
        data = Path(localpath).read_bytes()
        self.files[norm] = data
        self.stats[norm] = _MockRemoteStat(stat.S_IFREG | 0o0600, self.expected_uid, len(data))

    def get(self, remotepath: str, localpath: str) -> None:
        norm = posixpath.normpath(remotepath)
        if norm not in self.files:
            raise FileNotFoundError(norm)
        Path(localpath).write_bytes(self.files[norm])

    def open(self, path: str, mode: str = "r") -> io.BytesIO:
        norm = posixpath.normpath(path)
        if norm not in self.files:
            raise FileNotFoundError(norm)
        return io.BytesIO(self.files[norm])

    def chmod(self, path: str, mode: int) -> None:
        norm = posixpath.normpath(path)
        old = self.stats[norm]
        self.stats[norm] = _MockRemoteStat(stat.S_IFMT(old.st_mode) | (mode & 0o7777), old.st_uid, old.st_size)

    def rename(self, oldpath: str, newpath: str) -> None:
        old_norm = posixpath.normpath(oldpath)
        new_norm = posixpath.normpath(newpath)
        self.files[new_norm] = self.files.pop(old_norm)
        self.stats[new_norm] = self.stats.pop(old_norm)

    def remove(self, path: str) -> None:
        norm = posixpath.normpath(path)
        self.files.pop(norm, None)
        self.stats.pop(norm, None)

    def normalize(self, path: str) -> str:
        return posixpath.normpath(path)

    def statvfs(self, path: str) -> _MockStatVFS:
        return self.vfs


def _write_local_backup_set(backup_dir: Path, payload: bytes = b"encrypted-dump-bytes") -> tuple[str, BackupManifest]:
    bid = generate_backup_id()
    enc_path = backup_dir / f"{bid}.enc"
    meta_path = backup_dir / f"{bid}.meta.json"
    enc_path.write_bytes(payload)
    ct_sha = hashlib.sha256(payload).hexdigest()
    manifest = BackupManifest(
        backup_id=bid,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        source_database="war_alarm",
        plaintext_sha256=ct_sha,
        ciphertext_sha256=ct_sha,
        plaintext_bytes=len(payload),
        ciphertext_bytes=len(payload),
        key_id_hex=compute_key_id(b"k" * 32).hex(),
        is_weekly=False,
        status="verified",
    )
    meta_path.write_text(json.dumps(manifest.__dict__, indent=2), encoding="utf-8")
    return bid, manifest


def test_sftp_preupload_capacity_checks(tmp_path: Path) -> None:
    bid, manifest = _write_local_backup_set(tmp_path)

    # 1. Remote > 80% used -> RemoteCapacityError immediately
    sftp_full = _Stage3MockSFTP(expected_uid=1001, used_pct=81.5, total_gb=10.0)
    uploader = SFTPOffsiteUploader(
        remote_root="/incoming",
        expected_uid=1001,
        max_retries=2,
        retry_backoff_base_sec=0.1,
    )
    with pytest.raises(RemoteCapacityError, match="exceeds limit"):
        uploader.upload_backup_set(bid, tmp_path, manifest, sftp=sftp_full)

    # 2. Remote insufficient 256 MiB margin -> RemoteCapacityError
    sftp_tight = _Stage3MockSFTP(expected_uid=1001, used_pct=50.0, total_gb=0.3)
    with pytest.raises(RemoteCapacityError, match="Insufficient space"):
        uploader.upload_backup_set(bid, tmp_path, manifest, sftp=sftp_tight)

    # 3. Single set > max_set_bytes (1.5 GiB ceiling) -> RemoteCapacityError
    sftp_ok = _Stage3MockSFTP(expected_uid=1001, used_pct=15.0, total_gb=10.0)
    tiny_cap_uploader = SFTPOffsiteUploader(
        remote_root="/incoming",
        expected_uid=1001,
        max_set_bytes=512,
        max_retries=0,
    )
    with pytest.raises(RemoteCapacityError, match="exceeds max limit"):
        tiny_cap_uploader.upload_backup_set(bid, tmp_path, manifest, sftp=sftp_ok)

    # 4. require_capacity_check=True without statvfs -> fail-closed
    no_vfs_client = _Stage3MockSFTP(expected_uid=1001)
    delattr(_Stage3MockSFTP, "statvfs") if False else None
    no_vfs_uploader = SFTPOffsiteUploader(
        remote_root="/incoming",
        expected_uid=1001,
        require_capacity_check=True,
        max_retries=0,
    )
    no_vfs_proxy = SimpleNamespace(
        lstat=no_vfs_client.lstat,
        put=no_vfs_client.put,
        get=no_vfs_client.get,
        open=no_vfs_client.open,
        chmod=no_vfs_client.chmod,
        rename=no_vfs_client.rename,
        remove=no_vfs_client.remove,
        normalize=no_vfs_client.normalize,
    )
    with pytest.raises(RemoteCapacityError, match="does not support statvfs"):
        no_vfs_uploader.upload_backup_set(bid, tmp_path, manifest, sftp=no_vfs_proxy)

    # 5. Valid 10 GB /incoming at 15% used succeeds
    res = uploader.upload_backup_set(bid, tmp_path, manifest, sftp=sftp_ok)
    assert res.remote_enc_path == f"/incoming/{bid}.enc"


def test_open_paramiko_sftp_client_enforces_reject_policy_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import war_alarm.backup.sftp as sftp_mod

    key_file = tmp_path / "id_ed25519"
    key_file.write_text("dummy-private-key", encoding="utf-8")
    key_file.chmod(0o600)

    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("10.30.1.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey\n", encoding="utf-8")
    known_hosts.chmod(0o600)

    class _FakeRejectPolicy:
        pass

    fake_sftp_channel = MagicMock()
    fake_ssh_instance = MagicMock()
    fake_ssh_instance.get_host_keys.return_value = {"10.30.1.10": object()}
    fake_ssh_instance.open_sftp.return_value = fake_sftp_channel

    fake_paramiko = SimpleNamespace(
        SSHClient=MagicMock(return_value=fake_ssh_instance),
        RejectPolicy=_FakeRejectPolicy,
    )
    monkeypatch.setattr(sftp_mod, "paramiko", fake_paramiko)

    # Missing known_hosts -> RemoteHostKeyError
    with pytest.raises(RemoteHostKeyError):
        with open_paramiko_sftp_client(
            host="10.30.1.10",
            username="waralarm-backup",
            key_path=key_file,
            known_hosts_path=None,
        ):
            pass

    # Symlink known_hosts -> RemoteHostKeyError
    symlink_kh = tmp_path / "known_hosts_link"
    os.symlink(known_hosts, symlink_kh)
    with pytest.raises(RemoteHostKeyError, match="regular non-symlink"):
        with open_paramiko_sftp_client(
            host="10.30.1.10",
            username="waralarm-backup",
            key_path=key_file,
            known_hosts_path=symlink_kh,
        ):
            pass

    # Empty host keys -> RemoteHostKeyError
    fake_ssh_instance.get_host_keys.return_value = {}
    with pytest.raises(RemoteHostKeyError, match="zero trusted host keys"):
        with open_paramiko_sftp_client(
            host="10.30.1.10",
            username="waralarm-backup",
            key_path=key_file,
            known_hosts_path=known_hosts,
        ):
            pass

    # Happy path verifies RejectPolicy, load_host_keys, look_for_keys=False, allow_agent=False, clean close
    fake_ssh_instance.reset_mock()
    fake_ssh_instance.get_host_keys.return_value = {"10.30.1.10": object()}
    fake_ssh_instance.open_sftp.return_value = fake_sftp_channel
    with open_paramiko_sftp_client(
        host="10.30.1.10",
        port=22,
        username="waralarm-backup",
        key_path=key_file,
        known_hosts_path=known_hosts,
    ) as client:
        assert client is fake_sftp_channel

    assert isinstance(fake_ssh_instance.set_missing_host_key_policy.call_args.args[0], _FakeRejectPolicy)
    fake_ssh_instance.load_host_keys.assert_called_once_with(str(known_hosts))
    conn_kwargs = fake_ssh_instance.connect.call_args.kwargs
    assert conn_kwargs["look_for_keys"] is False
    assert conn_kwargs["allow_agent"] is False
    fake_sftp_channel.close.assert_called_once()
    fake_ssh_instance.close.assert_called_once()


def test_fetch_backup_set_and_cli_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    bid, manifest = _write_local_backup_set(src_dir, b"ciphertext-stage3-payload")

    sftp = _Stage3MockSFTP(expected_uid=1001)
    # Seed /restore with strict root:waralarm-backup 0550 dir and 0440 files
    enc_bytes = (src_dir / f"{bid}.enc").read_bytes()
    meta_bytes = (src_dir / f"{bid}.meta.json").read_bytes()
    sftp.files[f"/restore/{bid}.enc"] = enc_bytes
    sftp.stats[f"/restore/{bid}.enc"] = _MockRemoteStat(stat.S_IFREG | 0o0440, 0, len(enc_bytes))
    sftp.files[f"/restore/{bid}.meta.json"] = meta_bytes
    sftp.stats[f"/restore/{bid}.meta.json"] = _MockRemoteStat(stat.S_IFREG | 0o0440, 0, len(meta_bytes))

    uploader = SFTPOffsiteUploader(remote_root="/restore", expected_uid=1001)

    # 1. Invalid backup_id rejected strictly
    with pytest.raises(RemotePathTraversalError):
        uploader.fetch_backup_set("../etc/passwd", dst_dir, sftp=sftp)

    # 2. World-readable /restore (0555) rejected
    sftp.stats["/restore"] = _MockRemoteStat(stat.S_IFDIR | 0o0555, 0, 4096)
    with pytest.raises(UnverifiedRemoteStorageError, match="overly permissive"):
        uploader.fetch_backup_set(bid, dst_dir, sftp=sftp)
    sftp.stats["/restore"] = _MockRemoteStat(stat.S_IFDIR | 0o0550, 0, 4096)

    # 3. Symlink in /restore rejected
    sftp.stats["/restore"] = _MockRemoteStat(stat.S_IFLNK | 0o0777, 0, 0)
    with pytest.raises(SymlinkSecurityError):
        uploader.fetch_backup_set(bid, dst_dir, sftp=sftp)
    sftp.stats["/restore"] = _MockRemoteStat(stat.S_IFDIR | 0o0550, 0, 4096)

    # 4. Tampered remote ciphertext triggers RemoteChecksumMismatchError without keeping dst files
    sftp.files[f"/restore/{bid}.enc"] = b"x" * len(enc_bytes)
    with pytest.raises(RemoteChecksumMismatchError, match="SHA-256 mismatch"):
        uploader.fetch_backup_set(bid, dst_dir, sftp=sftp)
    assert not (dst_dir / f"{bid}.enc").exists()

    # 5. Valid fetch downloads and verifies cleanly
    sftp.files[f"/restore/{bid}.enc"] = enc_bytes
    res = uploader.fetch_backup_set(bid, dst_dir, sftp=sftp)
    assert res.local_enc_path.exists()
    assert res.local_meta_path.exists()
    assert res.ciphertext_bytes == len(enc_bytes)

    # 6. CLI `war-alarm backup fetch-sftp --remote-root /restore --backup-id <id>` wires BackupService + DisasterRecoveryRestorer
    import war_alarm.backup.service as service_mod
    import war_alarm.cli as cli_mod

    monkeypatch.setattr(
        cli_mod,
        "get_settings",
        lambda: Settings(
            environment="testing",
            database_url="sqlite:///main.db",
            test_database_url="sqlite:///test_war_alarm.db",
            backup_dir=dst_dir,
            backup_sftp_expected_uid=1001,
            backup_sftp_remote_root="/incoming",
        ),
    )
    monkeypatch.setattr(
        service_mod,
        "open_paramiko_sftp_client",
        lambda **kwargs: pytest.helpers if False else _null_sftp_cm(sftp),
    )
    fake_restorer_instance = MagicMock()
    fake_restorer_instance.restore_and_verify.return_value = DrillVerificationReport(
        backup_id=bid,
        target_database="war_alarm_drill_test",
        started_at_utc=datetime.now(timezone.utc).isoformat(),
        finished_at_utc=datetime.now(timezone.utc).isoformat(),
        duration_ms=500,
        ciphertext_verified=True,
        plaintext_verified=True,
        schema_verified=True,
        tables_verified=True,
        sequences_verified=True,
        alembic_version="0001_head",
        status="success",
        error_message=None,
    )
    fake_restorer_cls = MagicMock(return_value=fake_restorer_instance)
    monkeypatch.setattr(service_mod, "DisasterRecoveryRestorer", fake_restorer_cls)

    exit_code = cli_main(
        [
            "backup",
            "fetch-sftp",
            "--remote-root",
            "/restore",
            "--backup-id",
            bid,
            "--restore-drill",
        ]
    )
    assert exit_code == 0
    fake_restorer_instance.restore_and_verify.assert_called_once()


from contextlib import contextmanager


@contextmanager
def _null_sftp_cm(sftp):
    yield sftp
