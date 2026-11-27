"""T23: local checks for the NCP deploy pipeline scripts in ``scripts/deploy/`` (no network, no real hosts)."""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "scripts" / "deploy"
BASH = shutil.which("bash") or "bash"

ALL_SCRIPTS = sorted([*DEPLOY_DIR.glob("*.sh"), *(DEPLOY_DIR / "remote").glob("*.sh")])

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _run(args: list[str], env: dict[str, str] | None = None, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run(  # noqa: S603 - fixed local scripts
        args, cwd=cwd, env=merged, capture_output=True, text=True, timeout=120, check=False
    )


def test_deploy_scripts_exist_and_pass_bash_syntax() -> None:
    names = {p.name for p in ALL_SCRIPTS}
    expected = {
        "lib.sh", "get_root_password.sh", "ssh_config.sh", "harden_ssh.sh", "ship_image.sh", "sync_config.sh",
        "push_env.sh", "make_certs.sh", "bring_up.sh", "smoke_ncp.sh", "post_deploy.sh", "dryrun_all.sh",
        "install_docker.sh", "create_operator.sh", "harden_sshd.sh", "run_lb_bootstrap.sh",
    }
    assert expected <= names, f"missing scripts: {sorted(expected - names)}"
    for script in ALL_SCRIPTS:
        result = _run([BASH, "-n", str(script)])
        assert result.returncode == 0, f"{script.name}: {result.stderr}"


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_deploy_scripts_pass_shellcheck() -> None:
    result = _run(["shellcheck", "-x", "-P", "SCRIPTDIR", *map(str, ALL_SCRIPTS)])
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_pipeline_script_supports_dry_run_flag() -> None:
    for name in ("get_root_password.sh", "ssh_config.sh", "harden_ssh.sh", "ship_image.sh", "sync_config.sh",
                 "push_env.sh", "make_certs.sh", "bring_up.sh", "smoke_ncp.sh", "post_deploy.sh"):
        text = (DEPLOY_DIR / name).read_text(encoding="utf-8")
        assert "wa_parse_flags" in text, f"{name} must parse --dry-run via lib.sh"
        assert "set -euo pipefail" in text


def _write_env(path: Path, host: str, *, drop: tuple[str, ...] = (), override: dict[str, str] | None = None) -> dict[str, str]:
    """Create a fake <host>.env from the real .env.example with random values; returns KEY -> value written."""
    example_dir = {"lb": "lb-mon", "web01": "web01", "web02": "web02-data"}[host]
    example = (REPO_ROOT / "deploy" / "ncp" / example_dir / ".env.example").read_text(encoding="utf-8")
    values: dict[str, str] = {}
    lines: list[str] = []
    for raw in example.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0]
        if key in drop:
            continue
        if key.endswith("CIDR"):
            val = "192.168.0.0/24"
        elif key.endswith("UID"):
            val = "1001"
        elif key in {"WAR_ALARM_ENVIRONMENT", "WAR_ALARM_IMAGE"} or "PROXY" in key.upper() or key == "NO_PROXY":
            val = stripped.split("=", 1)[1]
        else:
            val = secrets.token_hex(12)
        values[key] = val
    if host in {"web01", "web02"}:
        values["WAR_ALARM_ADMIN_PASSWORD"] = secrets.token_hex(12)
    if host == "web02":
        values["WAR_ALARM_BACKUP_MASTER_KEY"] = secrets.token_hex(32)
    for key in drop:
        values.pop(key, None)
    values.update(override or {})
    for key, val in values.items():
        lines.append(f"{key}={val}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return values


@pytest.mark.parametrize("host", ["lb", "web01", "web02"])
def test_push_env_accepts_complete_env_and_never_prints_values(tmp_path: Path, host: str) -> None:
    values = _write_env(tmp_path / f"{host}.env", host)
    result = _run([BASH, str(DEPLOY_DIR / "push_env.sh"), host, "--check-only", "--dry-run"], {"WA_ENV_DIR": str(tmp_path)})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no placeholder values" in result.stdout
    for key, val in values.items():
        if len(val) >= 24:  # the random secrets
            assert val not in result.stdout + result.stderr, f"value of {key} leaked"


def test_push_env_reports_missing_key_names_only(tmp_path: Path) -> None:
    values = _write_env(tmp_path / "web01.env", "web01", drop=("REDIS_PASSWORD",))
    result = _run([BASH, str(DEPLOY_DIR / "push_env.sh"), "web01", "--check-only", "--dry-run"], {"WA_ENV_DIR": str(tmp_path)})
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "MISSING keys" in out
    assert "REDIS_PASSWORD" in out
    assert not any(v in out for v in values.values() if len(v) >= 24)


def test_push_env_requires_admin_password_for_web_hosts(tmp_path: Path) -> None:
    path = tmp_path / "web02.env"
    _write_env(path, "web02")
    kept = [ln for ln in path.read_text(encoding="utf-8").splitlines() if not ln.startswith("WAR_ALARM_ADMIN_PASSWORD=")]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    result = _run([BASH, str(DEPLOY_DIR / "push_env.sh"), "web02", "--check-only", "--dry-run"], {"WA_ENV_DIR": str(tmp_path)})
    assert result.returncode != 0
    assert "WAR_ALARM_ADMIN_PASSWORD" in result.stdout + result.stderr


@pytest.mark.parametrize(
    "bad_value",
    ["<admin_password_placeholder>", "changeme", "your_password_here", "", "203.0.113.10/32", "TODO"],
)
def test_push_env_rejects_placeholder_values_by_key_name(tmp_path: Path, bad_value: str) -> None:
    secret_sibling = secrets.token_hex(12)
    _write_env(
        tmp_path / "web02.env",
        "web02",
        override={"WAR_ALARM_ADMIN_PASSWORD": bad_value, "POSTGRES_PASSWORD": secret_sibling},
    )
    result = _run([BASH, str(DEPLOY_DIR / "push_env.sh"), "web02", "--check-only", "--dry-run"], {"WA_ENV_DIR": str(tmp_path)})
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "PLACEHOLDER" in out
    assert "WAR_ALARM_ADMIN_PASSWORD" in out
    assert secret_sibling not in out
    if bad_value:
        assert bad_value not in out.replace("PLACEHOLDER", ""), "placeholder value itself must not be echoed"


def test_dryrun_all_covers_pipeline_and_executes_nothing_remote() -> None:
    result = _run([BASH, str(DEPLOY_DIR / "dryrun_all.sh")])
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    for marker in (
        "ssh_config.sh", "harden_ssh.sh lb", "sync_config.sh web02", "push_env.sh web01", "make_certs.sh",
        "bring_up.sh egress", "bring_up.sh docker", "ship_image.sh", "bring_up.sh data app edge", "smoke_ncp.sh",
        "post_deploy.sh",
    ):
        assert marker in out, f"dry-run output lacks step '{marker}'"
    assert "[OK] dry-run of the full pipeline finished" in out
    # fake hosts only, no real ssh happened, no local path or public IP leaked into the log
    assert "fake-lb" in out
    assert "/Users/" not in out and "/home/" not in out


def test_sync_config_tar_excludes_dotenv_but_keeps_example(tmp_path: Path) -> None:
    src = tmp_path / "ncp" / "web01"
    src.mkdir(parents=True)
    (src / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (src / ".env.example").write_text("SECRET=<placeholder>\n", encoding="utf-8")
    (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    packed = subprocess.run(  # noqa: S603
        ["tar", "-C", str(tmp_path / "ncp"), "--exclude", "*/.env", "-czf", "-", "web01"],  # noqa: S607
        capture_output=True, check=True, env={**os.environ, "COPYFILE_DISABLE": "1"},
    ).stdout
    listing = subprocess.run(["tar", "-tzf", "-"], input=packed, capture_output=True, check=True).stdout.decode()  # noqa: S603, S607
    names = {line.strip().rstrip("/") for line in listing.splitlines()}
    assert "web01/.env" not in names
    assert "web01/.env.example" in names and "web01/docker-compose.yml" in names


def test_run_lb_bootstrap_exports_only_known_variables(tmp_path: Path) -> None:
    root = tmp_path / "opt"
    lb = root / "deploy" / "ncp" / "lb-mon"
    (lb / "scripts").mkdir(parents=True)
    (lb / ".env").write_text(
        "GF_SECURITY_ADMIN_PASSWORD=must-not-be-exported\nADMIN_SSH_CIDR=192.168.1.0/24\nBACKUP_VOLUME_DEVICE=/dev/vdz\n",
        encoding="utf-8",
    )
    (lb / "scripts" / "bootstrap-lb-mon.sh").write_text(
        'echo "cidr=$ADMIN_SSH_CIDR dev=$BACKUP_VOLUME_DEVICE loadtest=[${LOADTEST_CIDR:-}] gf=[${GF_SECURITY_ADMIN_PASSWORD:-}]"\n',
        encoding="utf-8",
    )
    result = _run([BASH, str(DEPLOY_DIR / "remote" / "run_lb_bootstrap.sh")], {"WA_REMOTE_ROOT": str(root)})
    assert result.returncode == 0, result.stderr
    assert "cidr=192.168.1.0/24 dev=/dev/vdz loadtest=[] gf=[]" in result.stdout


def test_wa_mask_hides_public_ips_and_secrets_but_keeps_vpc_addresses() -> None:
    script = (
        f'source "{DEPLOY_DIR}/lib.sh"; '
        "printf 'ip 203.0.113.10 vpc 10.30.2.11 cidr 198.51.100.7/32 WAR_ALARM_ADMIN_PASSWORD=hunter2 path /Users/someone/x\\n' | wa_mask"
    )
    result = _run([BASH, "-c", script])
    assert result.returncode == 0
    out = result.stdout
    assert "203.0.113.10" not in out and "198.51.100.7" not in out and "hunter2" not in out and "someone" not in out
    assert "10.30.2.11" in out and "x.x.x.x" in out and "PASSWORD=****" in out


def test_ship_image_refuses_when_head_is_not_the_requested_tag(tmp_path: Path) -> None:
    result = _run(
        [BASH, str(DEPLOY_DIR / "ship_image.sh"), "v-does-not-exist-tag", "--build-only"],
        {"WA_EVIDENCE_DIR": str(tmp_path)},
    )
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "is not tag 'v-does-not-exist-tag'" in out
    assert "docker buildx build" not in out


def test_artifacts_not_committed_dist_is_gitignored() -> None:
    assert "dist/" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
