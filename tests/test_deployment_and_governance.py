"""T12 deployment & governance integrity tests.

Static, offline verification only (no Docker daemon, no cloud API, no DB):
1. deploy/docker-compose.yml: migrate service, dependency chain, loopback ports,
   steady-state memory budget (<= 4096 MB).
2. Dockerfile non-root execution and Terraform ingress policy (no 5432/5433/8000).
3. Root and deploy `.env.example` both instantiate `Settings` without errors.
4. Standard wiki documents and tasks/T12_TASK.md exist with required sections.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from war_alarm.config import Settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "deploy" / "docker-compose.yml"
TERRAFORM_DIR = ROOT / "deploy" / "terraform"
STEADY_STATE_MEMORY_BUDGET_MB = 4096
LONG_RUNNING_SERVICES = ("api", "worker", "orchestrator")


def _parse_compose_services(text: str) -> dict[str, dict]:
    """Minimal indentation-based parser for the `services:` section (no PyYAML dependency)."""
    services: dict[str, dict] = {}
    in_services = False
    current: dict | None = None
    section: str | None = None
    dep_name: str | None = None

    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        if indent == 0:
            in_services = stripped == "services:"
            current = None
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":"):
            current = {"ports": [], "depends_on": {}, "restart": None, "mem_limit": None, "command": None}
            services[stripped[:-1]] = current
            section = None
            continue
        if current is None:
            continue
        if indent == 4:
            key, _, value = stripped.partition(":")
            value = value.strip()
            section = key if not value else None
            if key in ("restart", "mem_limit", "command", "user"):
                current[key] = value.strip("\"'") if key != "command" else value
        elif section == "ports" and indent == 6 and stripped.startswith("- "):
            current["ports"].append(stripped[2:].strip("\"'"))
        elif section == "depends_on" and indent == 6 and stripped.endswith(":"):
            dep_name = stripped[:-1]
            current["depends_on"][dep_name] = None
        elif section == "depends_on" and indent == 8 and stripped.startswith("condition:"):
            current["depends_on"][dep_name] = stripped.split(":", 1)[1].strip()
    return services


def _mem_to_mb(value: str) -> int:
    match = re.fullmatch(r"(\d+)([mMgG])", value)
    assert match, f"Unsupported mem_limit format: {value!r}"
    amount, unit = int(match.group(1)), match.group(2).lower()
    return amount * 1024 if unit == "g" else amount


def test_compose_migrate_chain_loopback_ports_and_memory_budget() -> None:
    services = _parse_compose_services(COMPOSE_PATH.read_text(encoding="utf-8"))
    assert {"db", "migrate", *LONG_RUNNING_SERVICES} <= set(services)

    migrate = services["migrate"]
    assert migrate["command"] == '["alembic", "upgrade", "head"]'
    assert migrate["restart"] == "no"
    assert migrate["mem_limit"] == "256m"
    assert migrate["depends_on"] == {"db": "service_healthy"}
    assert migrate["ports"] == [], "migrate must not publish any port"

    for name in LONG_RUNNING_SERVICES:
        deps = services[name]["depends_on"]
        assert deps.get("migrate") == "service_completed_successfully", name
        assert deps.get("db") == "service_healthy", name

    for name, svc in services.items():
        for port in svc["ports"]:
            assert port.startswith("127.0.0.1:"), f"{name} publishes non-loopback port {port!r}"

    steady_state = {n: s for n, s in services.items() if s["restart"] != "no"}
    assert "migrate" not in steady_state
    for name, svc in steady_state.items():
        assert svc["mem_limit"], f"{name} must declare mem_limit"
    total_mb = sum(_mem_to_mb(s["mem_limit"]) for s in steady_state.values())
    assert total_mb <= STEADY_STATE_MEMORY_BUDGET_MB, total_mb


def test_dockerfile_non_root_and_terraform_blocks_database_and_api_ingress() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    user_lines = re.findall(r"^USER\s+(\S+)", dockerfile, re.M)
    assert user_lines and user_lines[-1] == "10001:10001"

    tf_files = {p.name: p.read_text(encoding="utf-8") for p in TERRAFORM_DIR.glob("*.tf")}
    assert {"versions.tf", "variables.tf", "main.tf", "outputs.tf"} <= set(tf_files)
    combined = "\n".join(tf_files.values())

    # Only SSH (22) and optional HTTPS (443) may appear as inbound port ranges.
    ingress_ports = {int(p) for p in re.findall(r"^\s*(?:min|max)\s*=\s*(\d+)", combined, re.M)}
    assert ingress_ports == {22, 443}, ingress_ports
    assert not ingress_ports & {5432, 5433, 8000}
    assert not re.search(r"^\s*source\s*=\s*\"(0\.0\.0\.0/0|::/0)\"", combined, re.M)
    assert re.search(r"source\s*=\s*var\.admin_ssh_cidr", tf_files["main.tf"])
    assert "forbidden_ingress_ports = [5432, 5433, 8000]" in tf_files["main.tf"]
    assert "precondition" in tf_files["main.tf"]

    # 1 OCPU / 6 GB A1 Flex baseline (PROJECT_GUIDELINE.md 2.1).
    assert '"VM.Standard.A1.Flex"' in tf_files["variables.tf"]

    # Every sensitive variable must have no default value.
    blocks = re.findall(r'variable\s+"(\w+)"\s*\{(.*?)\n\}', tf_files["variables.tf"], re.S)
    sensitive = {name: body for name, body in blocks if re.search(r"sensitive\s*=\s*true", body)}
    assert {"admin_ssh_cidr", "tenancy_ocid", "compartment_ocid", "ssh_public_key"} <= set(sensitive)
    for name, body in sensitive.items():
        assert not re.search(r"^\s*default\s*=", body, re.M), f"sensitive variable {name} has a default"


@pytest.mark.parametrize("env_file", [".env.example", "deploy/.env.example"])
def test_env_examples_instantiate_settings(env_file: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for key in list(os.environ):
        if key.startswith("WAR_ALARM_"):
            monkeypatch.delenv(key, raising=False)

    path = ROOT / env_file
    settings = Settings(_env_file=path)

    text = path.read_text(encoding="utf-8")
    declared = set(re.findall(r"^#?\s*(WAR_ALARM_[A-Z0-9_]+)=", text, re.M))
    expected = {f"WAR_ALARM_{name.upper()}" for name in Settings.model_fields}
    assert expected - declared == set(), f"{env_file} missing Settings fields"
    assert declared - expected == set(), f"{env_file} declares unknown variables"

    # No concrete secret material in either template.
    assert not re.search(r"^WAR_ALARM_BACKUP_MASTER_KEY=[0-9a-fA-F]{64}\s*$", text, re.M)

    if env_file == ".env.example":
        assert settings.environment == "development"
        assert "@localhost:5432/" in settings.database_url
        assert "@localhost:5433/" in settings.restore_drill_database_url


WIKI_REQUIRED_SECTIONS: dict[str, tuple[str, ...]] = {
    "wiki/HOME.md": ("프로젝트 개요", "아키텍처", "문서 인덱스", "SESSION_HANDOFF.md"),
    "wiki/PROJECT_STATUS.md": ("구현 상태", "로컬 개발", "Docker Compose", "테스트 현황"),
    "wiki/TASKS.md": ("T00", "T12", "DONE", "검증 테스트"),
    "wiki/DECISIONS.md": (
        "ADR-0001", "ADR-0002", "ADR-0003", "ADR-0004",
        "- 상태:", "- 맥락:", "- 선택한 결정:", "- 고려한 대안:", "- 단점 및 위험:", "- 승인자:",
    ),
    "wiki/OPERATIONS.md": ("RPO", "RTO", "복구"),
    "wiki/TEST_PLAN.md": ("시나리오", "결과"),
    "wiki/SESSION_HANDOFF.md": (
        "# Session Handoff", "- 날짜:", "- 작업한 Task:", "- 사용자 승인 범위:", "- 실제 변경 파일:",
        "- 변경하지 않은 파일:", "- 실행한 명령:", "- 테스트와 실제 결과:", "- 실패한 테스트:",
        "- 발견한 문제:", "- 해결한 문제:", "- 아직 모르는 점:", "- 결정이 필요한 항목:",
        "- 현재 Git 상태 / 커밋:", "- 다음 세션의 권장 첫 작업:", "- 다음 세션에서 하지 말아야 할 작업:",
    ),
    "tasks/T12_TASK.md": ("Task ID", "T12", "DONE", "검증"),
}


def test_wiki_governance_documents_exist_with_required_sections() -> None:
    for rel_path, sections in WIKI_REQUIRED_SECTIONS.items():
        path = ROOT / rel_path
        assert path.is_file(), f"missing governance document: {rel_path}"
        text = path.read_text(encoding="utf-8")
        missing = [s for s in sections if s not in text]
        assert not missing, f"{rel_path} missing sections: {missing}"
