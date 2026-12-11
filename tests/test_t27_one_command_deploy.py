"""T27: one-command deploy wrapper (``scripts/deploy/go.sh``) and the relaxed clean-tree check of ``ship_image.sh``.

Everything runs locally against throw-away git repos and stub binaries: no NCP, no ssh, no real secrets.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "scripts" / "deploy"
GO = DEPLOY_DIR / "go.sh"
BASH = shutil.which("bash") or "bash"
STAGES = ("preflight", "infra", "app", "measure", "s1", "s4", "collect", "down")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None, reason="bash and git required")


def _run(args: list[str], env: dict[str, str] | None = None, cwd: Path = REPO_ROOT, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run(  # noqa: S603 - fixed local scripts and stubs
        args, cwd=cwd, env=merged, capture_output=True, text=True, timeout=180, check=False, input=stdin
    )


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t27", "-c", "user.email=t27@example.invalid", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],  # noqa: S607
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    return result.stdout


def _make_repo(tmp_path: Path, *, extra_scripts: bool = True) -> Path:
    """A minimal git repo that carries a copy of scripts/deploy (so WA_REPO resolves to the temp repo)."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copytree(DEPLOY_DIR, repo / "scripts" / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
    for host in ("lb-mon", "web01", "web02-data"):
        dest = repo / "deploy" / "ncp" / host
        dest.mkdir(parents=True)
        shutil.copy(REPO_ROOT / "deploy" / "ncp" / host / ".env.example", dest / ".env.example")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (repo / "evidence").mkdir()
    (repo / "evidence" / "keep.txt").write_text("tracked evidence\n", encoding="utf-8")
    (repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "tag", "rc-test")
    return repo


def _stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "wadir"
    (home / "env").mkdir(parents=True, exist_ok=True)
    return {
        "WA_HOME": str(home), "WA_ENV_DIR": str(home / "env"), "WA_DATE": "20261203",
        "WA_SSH_LB": "fake-lb", "WA_SSH_WEB01": "fake-web01", "WA_SSH_WEB02": "fake-web02",
        "K6_PC_IP": "192.0.2.77",
    }


# --------------------------------------------------------------------------------------------------------------------
# Step 1: ship_image.sh clean-tree check (evidence/ untracked is fine, everything else still fails)

def _ship_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    _stub(bin_dir, "docker", 'case "$*" in *"image inspect"*) echo linux/amd64 ;; *) : ;; esac\n')
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "WA_DATE": "20261203"}


def _ship(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run([BASH, str(repo / "scripts" / "deploy" / "ship_image.sh"), "rc-test", "--build-only"], env, cwd=repo)


def test_ship_image_ignores_untracked_files_under_evidence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    log_dir = repo / "evidence" / "infra" / "deploy_20261203"
    log_dir.mkdir(parents=True)
    (log_dir / "bring_up_data.log").write_text("log of an earlier step\n", encoding="utf-8")
    result = _ship(repo, _ship_env(tmp_path))
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "docker buildx build" in out and "not clean" not in out


def test_ship_image_fails_on_a_modified_tracked_file(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "src" / "app.py").write_text("print('changed')\n", encoding="utf-8")
    result = _ship(repo, _ship_env(tmp_path))
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "work tree is not clean" in out and "src/app.py" in out
    assert "docker buildx build" not in out


def test_ship_image_fails_on_untracked_file_outside_evidence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("stray file\n", encoding="utf-8")
    result = _ship(repo, _ship_env(tmp_path))
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "work tree is not clean" in out and "notes.txt" in out
    assert "docker buildx build" not in out


def test_ship_image_fails_on_a_modified_tracked_file_under_evidence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "evidence" / "keep.txt").write_text("edited\n", encoding="utf-8")
    result = _ship(repo, _ship_env(tmp_path))
    assert result.returncode != 0
    assert "work tree is not clean" in result.stdout + result.stderr


# --------------------------------------------------------------------------------------------------------------------
# go.sh: static checks and dry-run

def test_go_sh_exists_is_executable_and_parses() -> None:
    assert GO.is_file() and os.access(GO, os.X_OK)
    result = _run([BASH, "-n", str(GO)])
    assert result.returncode == 0, result.stderr
    assert 'WA_RELEASE_TAG="${WA_RELEASE_TAG:-release-2026-12-rc4}"' in GO.read_text(encoding="utf-8")


def test_go_sh_list_and_argument_errors() -> None:
    for stage in STAGES:
        result = _run([BASH, str(GO), stage, "--list"])
        assert result.returncode == 0 and result.stdout.split(), f"{stage}: {result.stderr}"
    assert _run([BASH, str(GO), "measure", "drill", "--list"]).stdout.split() == ["drill"]
    assert _run([BASH, str(GO), "nonsense"]).returncode != 0
    assert _run([BASH, str(GO), "measure", "nothing", "--list"]).returncode != 0
    assert _run([BASH, str(GO), "infra", "extra", "--list"]).returncode != 0
    unknown_from = _run([BASH, str(GO), "app", "--dry-run", "--from", "nope"], _isolated_env(Path(os.environ.get("TMPDIR", "/tmp"))))
    assert unknown_from.returncode != 0 and "unknown sub-step" in unknown_from.stdout + unknown_from.stderr


CLIPS = {
    "infra": "02_인프라", "app": "01_서비스소개", "measure": "04_성능", "s1": "05_S1", "s4": "06_S4", "down": "08_정리",
}
PUBLIC_IPV4 = re.compile(r"(?<![\d.])(?!10\.|127\.|0\.0\.0\.0)(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


@pytest.mark.parametrize("stage", STAGES)
def test_every_stage_supports_dry_run_without_leaking_or_writing(stage: str, tmp_path: Path) -> None:
    evidence = tmp_path / "evidence_out"
    env = {**_isolated_env(tmp_path), "WA_EVIDENCE_DIR": str(evidence), "WA_EVIDENCE_ROOT": str(tmp_path / "ev_root")}
    result = _run([BASH, str(GO), stage, "--dry-run"], env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert not evidence.exists() and not (tmp_path / "ev_root").exists(), "dry-run must not write evidence"
    assert "/Users/" not in out and "/home/" not in out
    assert not PUBLIC_IPV4.search(out), f"public IPv4 in dry-run output: {PUBLIC_IPV4.search(out)}"
    assert not re.search(r"ncp_iam_[A-Za-z0-9]|AIza[0-9A-Za-z_-]{20}|BEGIN [A-Z ]*PRIVATE KEY|discord\.com/api/webhooks/\d", out)
    if stage in CLIPS:
        assert f"지금 녹화 시작: {CLIPS[stage]}" in out
    if stage == "measure":
        for clip in ("04_성능", "07_백업복구", "03_보안"):
            assert f"지금 녹화 시작: {clip}" in out


def test_dry_run_measure_single_item_and_stage_specific_commands(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)
    one = _run([BASH, str(GO), "measure", "drill", "--dry-run"], env)
    out = one.stdout + one.stderr
    assert one.returncode == 0 and "measure/drill" in out and "measure/bench" not in out and "07_백업복구" in out
    expectations = {
        "infra": ["terraform init", "terraform plan", "-out=waralarm.tfplan", "terraform apply", "terraform destroy"],
        "app": ["getRootPassword", "harden_sshd.sh", "id -u waralarm-backup", "docker buildx build", "release-2026-12-rc4", "evidence_admin_lockdown.sh", "recheck-corrections"],
        "s4": ["gitleaks", "scenario/s4-dummy-secret", "example.org", "tinyproxy"],
        "s1": ["failover", "nginx_upstream_log.txt", "timeline.md"],
    }
    for stage, markers in expectations.items():
        text = (lambda r: r.stdout + r.stderr)(_run([BASH, str(GO), stage, "--dry-run"], env))
        for marker in markers:
            assert marker in text, f"{stage} dry-run lacks '{marker}'"
    infra = (lambda r: r.stdout + r.stderr)(_run([BASH, str(GO), "infra", "--dry-run"], env))
    assert "-auto-approve" not in infra, "terraform's own confirmation must stay"


def _filled_env_file(example: Path, dest: Path, *, blank: tuple[str, ...] = ()) -> None:
    keys = re.findall(r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=", example.read_text(encoding="utf-8"), flags=re.M)
    extra = ["WAR_ALARM_ADMIN_PASSWORD"] + (["WAR_ALARM_BACKUP_MASTER_KEY"] if "WAR_ALARM_BACKUP_SFTP_EXPECTED_UID" in keys else [])
    keys = list(dict.fromkeys([*keys, *extra]))  # push_env.sh also requires these operator-only keys
    dest.write_text("".join(f"{k}={'' if k in blank else 'realvalue-' + k.lower()}\n" for k in keys), encoding="utf-8")


def test_app_dry_run_passes_when_only_the_backup_uid_is_still_empty(tmp_path: Path) -> None:
    """On the operator PC the lb does not exist yet, so web02.env still lacks the uid that the uid step writes.

    The dry-run only *prints* that write, so the later env_web check must tolerate exactly that one open key."""
    env = _isolated_env(tmp_path)
    env_dir = Path(env["WA_ENV_DIR"])
    for dirname, name, blank in (("web01", "web01", ()), ("web02-data", "web02", ("WAR_ALARM_BACKUP_SFTP_EXPECTED_UID",))):
        _filled_env_file(REPO_ROOT / "deploy" / "ncp" / dirname / ".env.example", env_dir / f"{name}.env", blank=blank)
    result = _run([BASH, str(GO), "app", "--dry-run"], env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out[-1500:]
    assert "app/env_web" in out and "uid step" in out
    # a different open key must still fail
    (env_dir / "web02.env").write_text((env_dir / "web02.env").read_text(encoding="utf-8").replace("realvalue-postgres_password", ""), encoding="utf-8")
    failing = _run([BASH, str(GO), "app", "--dry-run"], env)
    assert failing.returncode != 0 and "env_web" in failing.stdout + failing.stderr


# --------------------------------------------------------------------------------------------------------------------
# runbook section 5 hints

def test_failure_hints_use_real_runbook_row_titles() -> None:
    text = GO.read_text(encoding="utf-8")
    titles = dict(re.findall(r"^    (\d+)\) echo '(.*)' ;;$", text, flags=re.M))
    assert len(titles) == 25
    runbook = (REPO_ROOT / "docs" / "DEPLOY_RUNBOOK.md").read_text(encoding="utf-8")
    section5 = runbook.split("## 5. 장애 대응 표", 1)[1].split("## 6.", 1)[0]
    first_column = [line.split("|")[1].strip() for line in section5.splitlines() if line.startswith("| ") and not line.startswith("| :-")]
    for number, title in titles.items():
        assert any(title in cell for cell in first_column), f"row title {number} not found in runbook section 5: {title}"
    referenced = {int(n) for n in re.findall(r"(?m)^    [a-z0-9_.| ]+\) echo \"([0-9 ]+)\" ;;$", text) for n in n.split()}
    assert referenced and referenced <= {int(n) for n in titles}


# --------------------------------------------------------------------------------------------------------------------
# go.sh real runs against stubs: failure report, --from, state, timing

def _measure_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = _make_repo(tmp_path)
    calls = tmp_path / "calls.txt"
    _stub(
        repo / "scripts" / "deploy", "measure.sh",
        f'echo "$1" >> "{calls}"\n[[ "$1" == "$FAIL_ITEM" ]] && {{ echo "measure stub failed: $1" >&2; exit 1; }}\necho "ok $1"\n',
    )
    bin_dir = tmp_path / "bin"
    _stub(bin_dir, "ssh", "exit 0\n")
    env = {**_isolated_env(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAIL_ITEM": "drill"}
    (tmp_path / "wadir" / "ncp.env").write_text("# no keys\n", encoding="utf-8")
    return repo, env


def test_failure_stops_with_runbook_hint_and_from_resumes(tmp_path: Path) -> None:
    repo, env = _measure_repo(tmp_path)
    go = repo / "scripts" / "deploy" / "go.sh"
    first = _run([BASH, str(go), "measure"], env, cwd=repo)
    out = first.stdout + first.stderr
    assert first.returncode == 1, out
    assert "실패: measure / drill" in out
    assert "`measure.sh drill`이 `FATAL: ... system identifier ... not configured`" in out
    assert "`measure.sh drill`이 `Catalog privilege audit failed`" in out
    assert "scripts/deploy/go.sh measure --from drill" in out
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").split() == ["bench", "backup", "drill"], "ratelimit must not run after the failure"

    evidence = repo / "evidence" / "infra" / "deploy_20261203"
    state = (evidence / ".go_state").read_text(encoding="utf-8")
    assert "measure.bench\t" in state and "measure.backup\t" in state and "measure.drill\t" not in state
    rows = [line.split("\t") for line in (evidence / "timing.tsv").read_text(encoding="utf-8").splitlines()]
    assert rows[0] == ["stage", "substep", "start_utc", "start_kst", "end_utc", "end_kst", "seconds", "status"]
    by_sub = {r[1]: r for r in rows[1:]}
    assert by_sub["bench"][7] == "OK" and by_sub["drill"][7] == "FAIL(1)"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", by_sub["bench"][2])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00", by_sub["bench"][3])
    assert by_sub["bench"][6].isdigit()
    assert (evidence / "go_measure.log").is_file()

    (tmp_path / "calls.txt").unlink()
    second = _run([BASH, str(go), "measure", "--from", "drill"], {**env, "FAIL_ITEM": ""}, cwd=repo)
    out2 = second.stdout + second.stderr
    assert second.returncode == 0, out2
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").split() == ["drill", "ratelimit"], "bench/backup must not run again"
    state2 = (evidence / ".go_state").read_text(encoding="utf-8")
    for sub in ("bench", "backup", "drill", "ratelimit"):
        assert f"measure.{sub}\t" in state2


def test_measure_single_item_runs_only_that_item(tmp_path: Path) -> None:
    repo, env = _measure_repo(tmp_path)
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "measure", "backup"], {**env, "FAIL_ITEM": ""}, cwd=repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").split() == ["backup"]


def test_preflight_reports_every_failure_at_once(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    env = _isolated_env(tmp_path)  # no ncp.env, no env files, HEAD is not the rc4 tag
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "preflight"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "preflight 실패 항목:" in out
    for sub in ("ncp_env", "env_files", "git"):
        assert f"실패: preflight / {sub}" in out
    assert "`push_env.sh`가 MISSING / PLACEHOLDER 출력" in out
    assert "`ship_image.sh`가 `HEAD is not tag`" in out


def test_preflight_ip_check_prints_only_ok_or_mismatch(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "terraform").mkdir()
    pc = "198.51.100.23"
    other = "203.0.113.99"
    (repo / "terraform" / "terraform.tfvars").write_text(f'admin_ssh_cidr = "{pc}/32"\n', encoding="utf-8")
    env = {**_isolated_env(tmp_path), "K6_PC_IP": pc}
    (tmp_path / "wadir" / "env" / "lb.env").write_text(f"LOADTEST_CIDR={other}/32\n", encoding="utf-8")
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "preflight", "--from", "ip"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert result.returncode == 1
    assert "terraform.tfvars admin_ssh_cidr: this PC is covered -> OK" in out
    assert "lb.env LOADTEST_CIDR: this PC is NOT covered -> MISMATCH" in out
    assert pc not in out and other not in out and "198.51.100" not in out and "203.0.113" not in out


def test_preflight_ip_check_catches_example_admin_ssh_cidr_in_lb_env(tmp_path: Path) -> None:
    """Regression (2026-12-06 deploy): lb.env ADMIN_SSH_CIDR left at the .env.example value locked SSH (UFW)."""
    repo = _make_repo(tmp_path)
    (repo / "terraform").mkdir()
    pc = "198.51.100.23"
    example = "203.0.113.10"  # deploy/ncp/lb-mon/.env.example value
    (repo / "terraform" / "terraform.tfvars").write_text(f'admin_ssh_cidr = "{pc}/32"\n', encoding="utf-8")
    env = {**_isolated_env(tmp_path), "K6_PC_IP": pc}
    (tmp_path / "wadir" / "env" / "lb.env").write_text(
        f"ADMIN_SSH_CIDR={example}/32\nLOADTEST_CIDR={pc}/32\n", encoding="utf-8"
    )
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "preflight", "--from", "ip"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "lb.env ADMIN_SSH_CIDR: this PC is NOT covered -> MISMATCH" in out
    assert "lb.env LOADTEST_CIDR: this PC is covered -> OK" in out
    assert pc not in out and example not in out


def test_app_uid_step_writes_only_that_key_without_printing_it(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    uid = "48273"
    bin_dir = tmp_path / "bin"
    _stub(bin_dir, "ssh", f'case "$*" in *"id -u"*) echo {uid} ;; *) : ;; esac\n')
    env = {**_isolated_env(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    (tmp_path / "wadir" / "ncp.env").write_text("# no keys\n", encoding="utf-8")
    secret = secrets.token_hex(12)
    web02 = tmp_path / "wadir" / "env" / "web02.env"
    web02.write_text(f"POSTGRES_PASSWORD={secret}\nWAR_ALARM_BACKUP_SFTP_EXPECTED_UID=\n# a comment\nWAR_ALARM_BACKUP_SFTP_PORT=22\n", encoding="utf-8")
    web02.chmod(0o640)
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "app", "--from", "uid"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert "app/uid" in out and "✔ app/uid" in out, out
    lines = web02.read_text(encoding="utf-8").splitlines()
    assert lines == [f"POSTGRES_PASSWORD={secret}", f"WAR_ALARM_BACKUP_SFTP_EXPECTED_UID={uid}", "# a comment", "WAR_ALARM_BACKUP_SFTP_PORT=22"]
    assert stat.S_IMODE(web02.stat().st_mode) == 0o600
    assert uid not in out and secret not in out
    # the stage then stops at env_web (web01.env is missing) - the failure report names the sub-step
    assert "실패: app / env_web" in out and "scripts/deploy/go.sh app --from env_web" in out

    # no active line yet -> the key is appended; an existing duplicate is collapsed to one line
    web02.write_text("A=1\nWAR_ALARM_BACKUP_SFTP_EXPECTED_UID=1\nWAR_ALARM_BACKUP_SFTP_EXPECTED_UID=2\n", encoding="utf-8")
    _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "app", "--from", "uid"], env, cwd=repo)
    assert web02.read_text(encoding="utf-8").splitlines() == ["A=1", f"WAR_ALARM_BACKUP_SFTP_EXPECTED_UID={uid}"]


def test_ask_yes_requires_exact_yes_and_infra_stops_on_no(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "terraform").mkdir()
    bin_dir = tmp_path / "bin"
    _stub(bin_dir, "terraform", 'case "$1" in plan) echo "Plan: 25 to add, 0 to change, 0 to destroy."; for i in 1; do echo "  # ncloud_public_ip.lb will be created"; done ;; *) echo "terraform $*" ;; esac\n')
    env = {**_isolated_env(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    (tmp_path / "wadir" / "ncp.env").write_text("# no keys\n", encoding="utf-8")
    go = str(repo / "scripts" / "deploy" / "go.sh")
    refused = _run([BASH, go, "infra", "--from", "plan"], env, cwd=repo, stdin="y\n")
    out = refused.stdout + refused.stderr
    assert refused.returncode == 1 and "apply cancelled" in out
    assert "추가 25개" in out and "공인 IP 생성 1개" in out
    assert "terraform apply" not in out.replace("terraform apply 를 실행할까요", "")
    approved = _run([BASH, go, "infra", "--from", "plan"], env, cwd=repo, stdin="yes\nno\n")
    out2 = approved.stdout + approved.stderr
    assert approved.returncode == 0, out2
    assert "terraform apply -input=false -no-color waralarm.tfplan" in out2
    assert "reproducibility proof skipped" in out2 and "terraform destroy" not in out2.replace("terraform destroy -> plan", "")


# --------------------------------------------------------------------------------------------------------------------
# collect (masking check)

def test_collect_flags_leaks_with_file_line_and_masked_value_only(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    env = _isolated_env(tmp_path)
    ip = "34.64.12.7"
    iam = "ncp_iam_" + secrets.token_hex(8)
    aiza = "AIza" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(35))
    hook = "https://discord.com/api/webhooks/123456789/" + secrets.token_hex(10)
    leaky = repo / "evidence" / "scenarios" / "leaky.txt"
    leaky.parent.mkdir(parents=True)
    leaky.write_text(
        "ok line with 10.30.2.11 127.0.0.1 0.0.0.0 192.168.1.5 and x.x.x.x\n"
        f"ip {ip}\nkey {iam}\ngemini {aiza}\nhook {hook}\n-----BEGIN OPENSSH PRIVATE KEY-----\nlog at /Users/someone/project/file\n",
        encoding="utf-8",
    )
    go = str(repo / "scripts" / "deploy" / "go.sh")
    result = _run([BASH, go, "collect"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    base = "evidence/scenarios/leaky.txt"
    assert f"{base}:2: public IPv4: 34.x.x.x" in out
    assert f"{base}:3: ncp_iam key: ncp_iam_****" in out
    assert f"{base}:4: Google API key: AIza****" in out
    assert f"{base}:5: Discord webhook: discord.com/api/webhooks/****" in out
    assert f"{base}:6: private key block: BEGIN ... PRIVATE KEY" in out
    assert re.search(rf"{re.escape(base)}:7: home path: (/Users/\*\*\*\*/|~/)", out)
    assert f"{base}:1:" not in out, "private/loopback/any addresses and masked x.x.x.x are not findings"
    for raw in (ip, iam, aiza, hook, "someone"):
        assert raw not in out, "raw secret leaked into the report"

    leaky.write_text("ip x.x.x.x vpc 10.30.2.11 ok\nkey ncp_iam_**** webhook discord.com/api/webhooks/**** home ~/x\n", encoding="utf-8")
    clean = _run([BASH, go, "collect"], env, cwd=repo)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "findings: 0" in clean.stdout


def test_collect_ignores_tracked_unchanged_evidence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "evidence" / "keep.txt").write_text("old 34.64.12.7 inside a committed file\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "committed evidence")
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "collect"], _isolated_env(tmp_path), cwd=repo)
    assert result.returncode == 0, result.stdout + result.stderr


# --------------------------------------------------------------------------------------------------------------------
# S1 timeline from a fixture summary (no NCP)

def test_s1_timeline_is_generated_from_failover_summary(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    env = _isolated_env(tmp_path)
    (tmp_path / "wadir" / "ncp.env").write_text("# no keys\n", encoding="utf-8")
    s1 = repo / "evidence" / "scenarios" / "s1_20261203"
    s1.mkdir(parents=True)
    summary = {
        "zero_downtime_transition": True,
        "fault_injection": {
            "fault_start_epoch_ms": 1_796_000_000_000, "fault_start_iso": "2026-11-30T23:33:20Z",
            "fault_done_iso": "2026-11-30T23:33:22Z", "recover_cmd_iso": "2026-11-30T23:34:40Z", "recover_done_iso": "2026-11-30T23:34:45Z",
        },
        "failure_breakdown": {"fault_window_failed_requests": 0, "total_failed_requests_k6": 0},
        "post_stop_stabilization": {
            "fault_done_to_first_ok_ms": 800, "stabilized_confirmed_iso": "2026-11-30T23:33:25Z",
            "fault_done_to_stabilized_confirmed_ms": 3000, "post_stop_degraded_probe_count": 1,
        },
        "prometheus": {"alert_range_timeline": {"10.30.2.11:8000": {
            "pending": {"first_seen_iso": "2026-11-30T23:33:30Z", "last_seen_iso": "2026-11-30T23:34:20Z", "samples": 9},
            "firing": {"first_seen_iso": "2026-11-30T23:34:25Z", "last_seen_iso": "2026-11-30T23:34:50Z", "samples": 5},
        }}},
    }
    import json

    (s1 / "failover_drill_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    result = _run([BASH, str(repo / "scripts" / "deploy" / "go.sh"), "s1", "--from", "timeline"], env, cwd=repo)
    out = result.stdout + result.stderr
    assert "✔ s1/timeline" in out, out
    timeline = (s1 / "timeline.md").read_text(encoding="utf-8")
    assert "2026-11-30 23:33:20 | 2026-12-01 08:33:20 | `fault_start_epoch_ms`" in timeline, "UTC and KST columns (+9 h)"
    assert "2026-11-30 23:33:00 | 2026-12-01 08:33:00 | k6 시작(추정" in timeline
    assert "`WarAlarmApiDown` pending" in timeline and "2026-11-30 23:33:30" in timeline
    checklist = (s1 / "checklist.md").read_text(encoding="utf-8")
    assert "- [x] 무중단 전환" in checklist and "- [x] 안정화 ≤ 30 s" in checklist and "- [x] 정지 완료 후 지연 프로브" in checklist


# --------------------------------------------------------------------------------------------------------------------
# release tag references (T27 Step 4)

def test_release_tag_references_point_at_rc4_except_history() -> None:
    must_be_rc4 = [
        "README.md", "docs/DEPLOY_RUNBOOK.md", "scenarios/S1_web01_down_under_load.md", "scenarios/S4_dummy_secret_leak_and_egress.md",
        "scripts/deploy/dryrun_all.sh", "scripts/deploy/ship_image.sh", "scripts/deploy/go.sh",
    ]
    for rel in must_be_rc4:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "release-2026-12-rc3" not in text, f"{rel} still targets rc3"
        assert "release-2026-12-rc4" in text, f"{rel} does not mention rc4"


# --------------------------------------------------------------------------------------------------------------------
# Step 6: Grafana dashboard provisioning

def test_grafana_dashboard_is_provisioned_and_uses_only_real_metrics() -> None:
    import json

    lb = REPO_ROOT / "deploy" / "ncp" / "lb-mon"
    dashboard = json.loads((lb / "grafana" / "dashboards" / "waralarm-ops.json").read_text(encoding="utf-8"))
    assert dashboard["uid"] == "waralarm-ops" and len(dashboard["panels"]) >= 10
    metrics_src = (REPO_ROOT / "src" / "war_alarm" / "api" / "metrics.py").read_text(encoding="utf-8")
    defined = set(re.findall(r'"(war_alarm_[a-z_]+)"', metrics_src))
    exprs = [t["expr"] for p in dashboard["panels"] for t in p.get("targets", [])]
    used = {m for e in exprs for m in re.findall(r"\b(war_alarm_[a-z_]+)", e)}
    assert used, "dashboard must query WarAlarm metrics"
    for name in used:
        base = re.sub(r"_(bucket|sum|count)$", "", name)
        assert base in defined, f"dashboard queries unknown metric {name}"
    assert any("up{job=\"waralarm-api\"}" in e for e in exprs), "S1 fail-over panel needs up{job=waralarm-api}"
    assert any("histogram_quantile(0.95" in e and "/api/v1/map/incidents" in e for e in exprs)
    for panel in dashboard["panels"]:
        if panel["type"] != "text":
            assert panel["datasource"]["uid"] == "prometheus"
    notes = [p for p in dashboard["panels"] if p["type"] == "text"]
    assert notes and all("워커 메트릭 미수집" in p["options"]["content"] for p in notes), "unscraped worker metrics must be explained, not charted empty"
    assert not any("war_alarm_llm" in e for e in exprs), "worker-only LLM metrics are not scraped"

    provider = (lb / "grafana" / "provisioning" / "dashboards" / "waralarm.yml").read_text(encoding="utf-8")
    compose = (lb / "docker-compose.yml").read_text(encoding="utf-8")
    assert "path: /etc/waralarm/grafana-dashboards" in provider
    assert "./grafana/dashboards:/etc/waralarm/grafana-dashboards:ro" in compose
    assert "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH: /etc/waralarm/grafana-dashboards/waralarm-ops.json" in compose
    assert "uid: prometheus" in (lb / "grafana" / "provisioning" / "datasources" / "prometheus.yml").read_text(encoding="utf-8")
    assert "GF_SECURITY_ADMIN_PASSWORD: ${GF_SECURITY_ADMIN_PASSWORD:?" in compose, "admin password must keep coming from the env"
