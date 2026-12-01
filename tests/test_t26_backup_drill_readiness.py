"""T26: backup SFTP key placement, restore-drill DB in the web02 compose, and the measure.sh wrapper (no network, no real hosts)."""

from __future__ import annotations

import os
from pathlib import Path
import py_compile
import re
import shutil
import subprocess

import pytest

from war_alarm.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "scripts" / "deploy"
WEB02_DIR = REPO_ROOT / "deploy" / "ncp" / "web02-data"
BASH = shutil.which("bash") or "bash"
FAKE_HOSTS = {"WA_SSH_LB": "fake-lb", "WA_SSH_WEB01": "fake-web01", "WA_SSH_WEB02": "fake-web02"}

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _service_block(compose: str, name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(?P<body>(?:    .*\n|\n)+)", compose, re.M)
    assert match, f"service {name} not found"
    return match.group("body")


def test_drill_db_is_an_opt_in_isolated_postgres16_service() -> None:
    compose = (WEB02_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    block = _service_block(compose, "db-drill")
    assert 'profiles: ["drill"]' in block, "drill DB must not start with a plain `up`"
    assert "image: postgres:16-alpine" in block, "same major version as the operational DB"
    assert '"127.0.0.1:5433:5432"' in block, "host binding must be loopback only"
    assert "10.30." not in block and "0.0.0.0" not in block  # noqa: S104 - asserting the absence of a wildcard bind
    assert "pg_drill_data:/var/lib/postgresql/data" in block, "own volume, never pg_data"
    assert not re.search(r"(?<!drill_)pg_data", block)
    assert re.search(r"mem_limit:\s*\d+m", block), "drill DB needs a memory limit"
    # the app's catalog audit checks the role named war_alarm and refuses a cluster that hosts a war_alarm database
    assert "POSTGRES_USER: war_alarm" in block
    assert "POSTGRES_DB: postgres" in block
    assert "pg_drill_data:" in compose.split("\nvolumes:\n", 1)[1]
    for svc in ("orchestrator", "api", "worker", "migrate"):
        assert "db-drill" not in _service_block(compose, svc), f"{svc} must not depend on the drill DB"


def test_web02_env_example_drill_keys_pass_settings_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("WAR_ALARM_"):
            monkeypatch.delenv(key, raising=False)
    text = (WEB02_DIR / ".env.example").read_text(encoding="utf-8")
    raw: dict[str, str] = {}
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            raw[key] = val
    values = {k: re.sub(r"<[a-z_0-9]*placeholder>", "pw0123456789abcdef", v) for k, v in raw.items()}
    assert {"DRILL_POSTGRES_PASSWORD", "WAR_ALARM_RESTORE_DRILL_DATABASE_URL", "WAR_ALARM_RESTORE_DRILL_ADMIN_URL"} <= set(values)
    assert raw["DRILL_POSTGRES_PASSWORD"] != raw["POSTGRES_PASSWORD"], "distinct placeholders: the example asks for two passwords"
    assert raw["DRILL_POSTGRES_PASSWORD"] in raw["WAR_ALARM_RESTORE_DRILL_DATABASE_URL"], "URL and compose password use one placeholder"
    assert "@db-drill:5432/war_alarm_drill_test" in values["WAR_ALARM_RESTORE_DRILL_DATABASE_URL"]
    assert "@db-drill:5432/postgres" in values["WAR_ALARM_RESTORE_DRILL_ADMIN_URL"]
    assert "WAR_ALARM_RESTORE_DRILL_EXPECTED_CLUSTER_ID" not in values, "cluster ids are read per run by measure-drill.sh"
    settings = Settings(
        environment="production",
        admin_password="x" * 16,
        database_url=values["WAR_ALARM_DATABASE_URL"],
        test_database_url=values["WAR_ALARM_TEST_DATABASE_URL"],
        restore_drill_database_url=values["WAR_ALARM_RESTORE_DRILL_DATABASE_URL"],
        restore_drill_admin_url=values["WAR_ALARM_RESTORE_DRILL_ADMIN_URL"],
        _env_file=None,
    )
    assert "db-drill" in settings.restore_drill_database_url


def test_lb_sshd_dropin_reads_keys_from_a_root_owned_file() -> None:
    conf = (REPO_ROOT / "deploy" / "ncp" / "lb-mon" / "sshd" / "99-waralarm-sftp.conf").read_text(encoding="utf-8")
    # home is /nonexistent, so ~/.ssh/authorized_keys can never be found (verified against a real sshd in T26)
    assert "AuthorizedKeysFile /etc/ssh/waralarm_authorized_keys/%u" in conf
    assert "ChrootDirectory /var/backups/waralarm_jail" in conf and "ForceCommand internal-sftp" in conf
    bootstrap = (REPO_ROOT / "deploy" / "ncp" / "lb-mon" / "scripts" / "bootstrap-lb-mon.sh").read_text(encoding="utf-8")
    assert "install -d -m 0755 -o root -g root /etc/ssh/waralarm_authorized_keys" in bootstrap
    assert bootstrap.index("waralarm_authorized_keys") < bootstrap.index("sshd -t"), "directory exists before sshd is reloaded"


def test_web02_remote_scripts_compile_and_are_synced_with_the_compose_dir() -> None:
    for name in ("measure-drill.sh", "measure-backup.sh"):
        assert (WEB02_DIR / "scripts" / name).is_file(), "must live under deploy/ncp/web02-data so sync_config.sh ships it"
    py_compile.compile(str(WEB02_DIR / "scripts" / "drill_rowcount.py"), doraise=True)
    drill = (WEB02_DIR / "scripts" / "measure-drill.sh").read_text(encoding="utf-8")
    assert "trap cleanup EXIT" in drill, "drill cluster must be removed even when the drill fails"
    assert "label=com.docker.compose.volume=pg_drill_data" in drill
    assert '"$op_id" != "$dr_id"' in drill


def _run(args: list[str], env: dict[str, str] | None = None, tmp: Path | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **FAKE_HOSTS, **(env or {})}
    if tmp is not None:
        merged["WA_EVIDENCE_DIR"] = str(tmp / "evidence")
        merged["WA_MEASURE_DIR"] = str(tmp / "measure")
    return subprocess.run(  # noqa: S603 - fixed local scripts
        args, cwd=REPO_ROOT, env=merged, capture_output=True, text=True, timeout=120, check=False
    )


@needs_bash
def test_setup_backup_sftp_dry_run_lists_all_steps_and_touches_nothing(tmp_path: Path) -> None:
    result = _run([BASH, str(DEPLOY_DIR / "setup_backup_sftp.sh"), "--dry-run"], tmp=tmp_path)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    for marker in (
        "1/5", "2/5", "3/5", "4/5", "5/5", 'from="10.30.2.12",restrict', "/etc/ssh/waralarm_authorized_keys",
        "/etc/waralarm/sftp/id_ed25519_backup", "known_hosts", "owner UID 10001", "put /etc/hostname /incoming/", "[OK] backup SFTP ready",
    ):
        assert marker in out, f"dry-run output lacks '{marker}'"
    assert "PRIVATE KEY" not in out
    assert not (tmp_path / "evidence").exists(), "dry-run must not write evidence"
    assert "/Users/" not in out and "/home/" not in out


@needs_bash
@pytest.mark.parametrize("item", ["bench", "backup", "drill", "ratelimit"])
def test_measure_sh_dry_run_for_each_item(item: str, tmp_path: Path) -> None:
    result = _run([BASH, str(DEPLOY_DIR / "measure.sh"), item, "--dry-run"], tmp=tmp_path)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert f"evidence/measure/{item}_" in out
    assert not (tmp_path / "measure").exists() and not (tmp_path / "evidence").exists()
    assert "/Users/" not in out and "/home/" not in out
    if item == "bench":
        assert "PROXY_JUMP=none" in out and "rate_limit_exempt.conf" in out and "<lb-public-ip>" in out
    if item == "drill":
        assert "restore_drill" in out and "drill_rowcount.py" in out
    if item == "ratelimit":
        assert "sha256" in out and "restore" in out.lower()


@needs_bash
def test_measure_sh_rejects_unknown_items() -> None:
    result = _run([BASH, str(DEPLOY_DIR / "measure.sh"), "everything"])
    assert result.returncode != 0
    assert "usage:" in result.stdout + result.stderr


def test_measure_sh_defines_rto_and_rpo_in_the_header() -> None:
    text = (DEPLOY_DIR / "measure.sh").read_text(encoding="utf-8")
    assert "RTO  =" in text and "RPO (data)" in text and "RPO (bound)" in text
    assert "max(backup schedule interval" in text
    # the exempt list must be restored on every exit path and verified
    assert "trap 'restore; rm -rf \"$tmp\"' EXIT" in text
    assert "sha256sum $EXEMPT_CONF" in text and "RESTORE FAILED" in text


def test_dryrun_all_includes_t26_steps() -> None:
    text = (DEPLOY_DIR / "dryrun_all.sh").read_text(encoding="utf-8")
    assert "setup_backup_sftp.sh" in text
    assert "for m in backup drill bench ratelimit" in text
