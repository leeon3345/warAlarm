"""Static and governance verification tests for Stage 3 NCP 3-VM IaC, host configs, and CI/PaC."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import py_compile
import re
import subprocess
import sys
import types
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TERRAFORM_NCP_DIR = ROOT / "terraform"
NCP_DEPLOY_DIR = ROOT / "deploy" / "ncp"
EXPECTED_NO_PROXY = (
    "127.0.0.1,localhost,10.30.1.10,10.30.2.11,10.30.2.12,"
    "169.254.169.254,169.254.169.53,169.254.169.54,"
    "169.254.1.5,169.254.80.160,db,redis,api,repo.ncloud.com"
)


def _extract_resource_block(tf_text: str, resource_type: str, resource_name: str) -> str:
    pattern = re.compile(
        rf'resource\s+"{re.escape(resource_type)}"\s+"{re.escape(resource_name)}"\s*\{{(.*?)\n\}}',
        re.DOTALL,
    )
    match = pattern.search(tf_text)
    assert match is not None, f'Missing resource "{resource_type}" "{resource_name}"'
    return match.group(1)


def _count_nacl_blocks(nacl_block: str, direction: str, default_repo_count: int) -> int:
    static_count = len(re.findall(rf"^\s*{direction}\s*\{{", nacl_block, re.MULTILINE))
    dynamic_count = len(re.findall(rf'^\s*dynamic\s+"{direction}"\s*\{{', nacl_block, re.MULTILINE))
    return static_count + (dynamic_count * default_repo_count)


def test_ncp_terraform_structure_specs_storage_and_nacl_limits() -> None:
    files = {p.name: p.read_text(encoding="utf-8") for p in TERRAFORM_NCP_DIR.glob("*.tf")}
    assert {"versions.tf", "variables.tf", "main.tf", "outputs.tf"} <= set(files)
    assert (TERRAFORM_NCP_DIR / "terraform.tfvars.example").is_file()
    assert (TERRAFORM_NCP_DIR / ".gitignore").is_file()

    # Check versions.tf uses NaverCloudPlatform/ncloud >= 4.0.7, Terraform >= 1.11.0 (use_lockfile GA), S3 remote backend
    assert 'required_version = ">= 1.11.0, < 2.0.0"' in files["versions.tf"]
    assert 'source  = "NaverCloudPlatform/ncloud"' in files["versions.tf"]
    assert ">= 4.0.7" in files["versions.tf"]
    assert 'backend "s3" {}' in files["versions.tf"]
    assert "support_vpc = true" in files["versions.tf"]
    assert (TERRAFORM_NCP_DIR / "backend.hcl.example").is_file()
    backend_example = (TERRAFORM_NCP_DIR / "backend.hcl.example").read_text(encoding="utf-8")
    assert "encrypt" in backend_example and "= true" in backend_example
    assert re.search(r"use_lockfile\s*=\s*true", backend_example)
    tf_gitignore = (TERRAFORM_NCP_DIR / ".gitignore").read_text(encoding="utf-8")
    assert ".terraform.lock.hcl" not in tf_gitignore
    assert "backend.hcl" in tf_gitignore
    lockfile = TERRAFORM_NCP_DIR / ".terraform.lock.hcl"
    assert lockfile.is_file()
    assert "registry.terraform.io/navercloudplatform/ncloud" in lockfile.read_text(encoding="utf-8")

    # Check sensitive variables have no defaults, login_key_name is external, and admin_ssh_cidr blocks 0.0.0.0/0
    var_blocks = re.findall(r'variable\s+"(\w+)"\s*\{(.*?)\n\}', files["variables.tf"], re.DOTALL)
    var_map = dict(var_blocks)
    sensitive_vars = {name: body for name, body in var_blocks if re.search(r"sensitive\s*=\s*true", body)}
    assert {"ncloud_access_key", "ncloud_secret_key", "admin_ssh_cidr"} <= set(sensitive_vars)
    assert "login_key_name" in var_map
    assert not re.search(r"^\s*default\s*=", var_map["login_key_name"], re.MULTILINE)
    for name, body in sensitive_vars.items():
        assert not re.search(r"^\s*default\s*=", body, re.MULTILINE), f"Sensitive var {name} must not have default"
    assert 'var.admin_ssh_cidr != "0.0.0.0/0"' in var_map["admin_ssh_cidr"]

    # Check CB1 100 GB total budget, g3 KVM specs, fixed NIC private IPs, single public IP, no generated login_key resource
    main_tf = files["main.tf"]
    assert 'resource "ncloud_login_key"' not in main_tf
    assert 'data "ncloud_login_key"' in main_tf
    assert main_tf.count('resource "ncloud_public_ip"') == 1
    assert 'server_instance_no = ncloud_server.lb_mon.instance_no' in main_tf
    assert 'hypervisor_type    = "KVM"' in main_tf
    assert len(re.findall(r'base_block_storage_volume_type\s*=\s*"CB1"', main_tf)) == 3
    # RHV-only disk encryption flag must NOT be set on KVM servers
    assert not re.search(r"^\s*is_encrypted_base_block_storage_volume\s*=", main_tf, re.MULTILINE)
    assert main_tf.count("#checkov:skip=CKV_NCP_6:") == 3
    assert 'volume_type        = "CB1"' in main_tf
    assert 'default     = 30' in files["variables.tf"]
    assert 'default     = 10' in files["variables.tf"]
    assert 'default     = 20' in files["variables.tf"]
    assert 'default     = 40' in files["variables.tf"]
    assert 'default     = "c2-g3"' in files["variables.tf"]
    assert 'default     = "s2-g3"' in files["variables.tf"]
    assert 'default     = "10.30.1.10"' in files["variables.tf"]
    assert 'default     = "10.30.2.11"' in files["variables.tf"]
    assert 'default     = "10.30.2.12"' in files["variables.tf"]

    # Check single ncloud_network_acl_rule per NACL, exact rule counts (30/40 and 31/40), and 197~199 DROP rules
    assert main_tf.count('resource "ncloud_network_acl_rule"') == 2
    pub_nacl = _extract_resource_block(main_tf, "ncloud_network_acl_rule", "public")
    priv_nacl = _extract_resource_block(main_tf, "ncloud_network_acl_rule", "private")

    pub_in = _count_nacl_blocks(pub_nacl, "inbound", default_repo_count=2)
    pub_out = _count_nacl_blocks(pub_nacl, "outbound", default_repo_count=2)
    assert (pub_in, pub_out) == (13, 17)
    assert pub_in + pub_out == 30 <= 40
    pub_in_section, pub_out_section = pub_nacl.split("# --- Outbound")
    assert "1024-65535" not in pub_in_section
    assert "32768-65535" in pub_in_section
    assert "1024-65535" in pub_out_section

    priv_in = _count_nacl_blocks(priv_nacl, "inbound", default_repo_count=2)
    priv_out = _count_nacl_blocks(priv_nacl, "outbound", default_repo_count=2)
    assert (priv_in, priv_out) == (16, 15)
    assert priv_in + priv_out == 31 <= 40

    # Worst-case NACL rule counts under variables.tf upper bound (length(var.ncp_repo_ips) <= 5)
    assert "length(var.ncp_repo_ips) <= 5" in var_map["ncp_repo_ips"]
    assert _count_nacl_blocks(pub_nacl, "inbound", default_repo_count=5) + _count_nacl_blocks(
        pub_nacl, "outbound", default_repo_count=5
    ) == 33 <= 40
    assert _count_nacl_blocks(priv_nacl, "inbound", default_repo_count=5) + _count_nacl_blocks(
        priv_nacl, "outbound", default_repo_count=5
    ) == 37 <= 40

    for acl_block in (pub_nacl, priv_nacl):
        for prio, proto in ((197, "TCP"), (198, "UDP"), (199, "ICMP")):
            assert acl_block.count(f"priority    = {prio}") == 2
            assert f'protocol    = "{proto}"' in acl_block
        assert acl_block.count('rule_action = "DROP"') == 6

    # Check all 3 stateful ACGs specify both inbound and outbound rules, and private ACGs exclude 0.0.0.0/0 outbound
    for acg_name in ("lb_mon", "web01", "web02_data"):
        acg_block = _extract_resource_block(main_tf, "ncloud_access_control_group_rule", acg_name)
        assert re.search(r"^\s*inbound\s*\{", acg_block, re.MULTILINE)
        assert re.search(r"^\s*outbound\s*\{", acg_block, re.MULTILINE)
        if acg_name in ("web01", "web02_data"):
            assert "0.0.0.0/0" not in acg_block

    # Confirm existing OCI terraform was left untouched
    assert (ROOT / "deploy" / "terraform" / "main.tf").is_file()


def test_checkov_custom_policies_exist_and_compile() -> None:
    policies_dir = TERRAFORM_NCP_DIR / "policies"
    assert (policies_dir / "__init__.py").is_file()
    yaml_policies = list(policies_dir.glob("*.yaml")) + list(policies_dir.glob("*.yml"))
    py_policies = [p for p in policies_dir.glob("*.py") if p.name != "__init__.py"]
    assert len(yaml_policies) + len(py_policies) >= 2

    for yp in yaml_policies:
        text = yp.read_text(encoding="utf-8")
        assert "metadata:" in text and "definition:" in text
        assert "CKV" in text

    for pp in py_policies:
        py_compile.compile(str(pp), doraise=True)


def _load_policy_module(module_name: str, file_path: Path) -> tuple[types.ModuleType, Any]:
    """Load a Checkov custom policy module, providing lightweight shims if checkov is absent."""
    saved_modules: dict[str, Any] = {}
    checkov_spec = importlib.util.find_spec("checkov")
    if checkov_spec is None:
        class _EnumVal:
            def __init__(self, value: str) -> None:
                self.value = value

        fake_enums = types.ModuleType("checkov.common.models.enums")
        fake_enums.CheckCategories = types.SimpleNamespace(
            NETWORKING=_EnumVal("NETWORKING"),
            GENERAL_SECURITY=_EnumVal("GENERAL_SECURITY"),
        )
        fake_enums.CheckResult = types.SimpleNamespace(PASSED="PASSED", FAILED="FAILED")

        class _FakeBaseResourceCheck:
            def __init__(self, name: str, id: str, categories: Any, supported_resources: Any) -> None:
                self.name = name
                self.id = id
                self.categories = categories
                self.supported_resources = supported_resources

        fake_base = types.ModuleType("checkov.terraform.checks.resource.base_resource_check")
        fake_base.BaseResourceCheck = _FakeBaseResourceCheck

        shim_map = {
            "checkov": types.ModuleType("checkov"),
            "checkov.common": types.ModuleType("checkov.common"),
            "checkov.common.models": types.ModuleType("checkov.common.models"),
            "checkov.common.models.enums": fake_enums,
            "checkov.terraform": types.ModuleType("checkov.terraform"),
            "checkov.terraform.checks": types.ModuleType("checkov.terraform.checks"),
            "checkov.terraform.checks.resource": types.ModuleType("checkov.terraform.checks.resource"),
            "checkov.terraform.checks.resource.base_resource_check": fake_base,
        }
        for name, mod in shim_map.items():
            saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod

    try:
        spec = importlib.util.spec_from_file_location(module_name, str(file_path))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        check_result_enum = sys.modules["checkov.common.models.enums"].CheckResult
        return module, check_result_enum
    finally:
        for name, orig in saved_modules.items():
            if orig is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = orig


def test_checkov_custom_policies_enforce_limits_and_security_guards() -> None:
    policies_dir = TERRAFORM_NCP_DIR / "policies"
    nacl_mod, check_result = _load_policy_module(
        "ncp_nacl_drop_and_single_public_ip_test",
        policies_dir / "ncp_nacl_drop_and_single_public_ip.py",
    )
    ports_mod, _ = _load_policy_module(
        "ncp_no_open_ssh_or_internal_ports_test",
        policies_dir / "ncp_no_open_ssh_or_internal_ports.py",
    )

    nacl_check = nacl_mod.NcpNaclExplicitDropsAndRuleLimit()
    server_ip_check = nacl_mod.NcpServerSpecAndPublicIpGuard()
    port_check = ports_mod.NcpNoOpenAdminOrInternalPorts()

    def _drops() -> list[dict[str, Any]]:
        return [
            {"priority": [197], "protocol": ["TCP"], "rule_action": ["DROP"], "port_range": ["1-65535"]},
            {"priority": [198], "protocol": ["UDP"], "rule_action": ["DROP"], "port_range": ["1-65535"]},
            {"priority": [199], "protocol": ["ICMP"], "rule_action": ["DROP"]},
        ]

    def _allows(count: int, start_prio: int = 10) -> list[dict[str, Any]]:
        return [
            {"priority": [start_prio + i], "protocol": ["TCP"], "rule_action": ["ALLOW"], "port_range": ["443"]}
            for i in range(count)
        ]

    # 1) Valid NACL with 7x duplicated Checkov unrendered dynamic stubs (14 + 5 + 13 + 5 = 37 <= 40) passes
    dyn_in = {"priority": ["120 + inbound.key"], "protocol": ["TCP"], "rule_action": ["ALLOW"], "ip_block": ["inbound.value"], "port_range": ["32768-65535"]}
    dyn_out = {"priority": ["110 + outbound.key"], "protocol": ["TCP"], "rule_action": ["ALLOW"], "ip_block": ["outbound.value"], "port_range": ["80"]}
    assert (
        nacl_check.scan_resource_conf(
            {
                "inbound": _allows(11) + _drops() + [dict(dyn_in) for _ in range(7)],
                "outbound": _allows(10) + _drops() + [dict(dyn_out) for _ in range(7)],
            }
        )
        == check_result.PASSED
    )

    # 2) Exceeding 40 via static rules (22 + 19 = 41) fails
    assert (
        nacl_check.scan_resource_conf(
            {
                "inbound": _allows(19) + _drops(),
                "outbound": _allows(16) + _drops(),
            }
        )
        == check_result.FAILED
    )

    # 3) Exceeding 40 via evaluated dynamic rules (e.g. 6 evaluated integer-priority rules pushing total to 41) fails
    assert (
        nacl_check.scan_resource_conf(
            {
                "inbound": _allows(17) + _allows(6, start_prio=120) + _drops(),
                "outbound": _allows(12) + _drops(),
            }
        )
        == check_result.FAILED
    )

    # 4) Exceeding worst-case dynamic expansion bound (36 static + 1 unrendered dynamic * 5 = 41 > 40) fails
    assert (
        nacl_check.scan_resource_conf(
            {
                "inbound": _allows(17) + _drops() + [dict(dyn_in)],
                "outbound": _allows(13) + _drops(),
            }
        )
        == check_result.FAILED
    )

    # 5) Missing explicit 199 ICMP DROP rule fails even when <= 40
    assert (
        nacl_check.scan_resource_conf(
            {
                "inbound": _allows(2) + _drops(),
                "outbound": _allows(2) + _drops()[:2],
            }
        )
        == check_result.FAILED
    )

    # 6) CKV_NCP_WARALARM_1 rejects open 0.0.0.0/0 SSH/internal ports and allows scoped CIDR / 443
    assert port_check.scan_resource_conf({"inbound": [{"rule_action": ["ALLOW"], "ip_block": ["0.0.0.0/0"], "port_range": ["22"]}]}) == check_result.FAILED
    assert port_check.scan_resource_conf({"inbound": [{"rule_action": ["ALLOW"], "ip_block": ["0.0.0.0/0"], "port_range": ["5432"]}]}) == check_result.FAILED
    assert port_check.scan_resource_conf({"inbound": [{"rule_action": ["ALLOW"], "ip_block": ["0.0.0.0/0"], "port_range": ["443"]}]}) == check_result.PASSED

    # 7) CKV_NCP_WARALARM_3 enforces CB1 <= 40 GB and restricts Public IP solely to lb_mon
    assert server_ip_check.scan_resource_conf({"base_block_storage_volume_type": ["CB1"], "base_block_storage_size": [40]}) == check_result.PASSED
    assert server_ip_check.scan_resource_conf({"base_block_storage_volume_type": ["FB1"], "base_block_storage_size": [20]}) == check_result.FAILED
    assert server_ip_check.scan_resource_conf({"base_block_storage_volume_type": ["CB1"], "base_block_storage_size": [50]}) == check_result.FAILED
    assert server_ip_check.scan_resource_conf({"server_instance_no": ["ncloud_server.lb_mon.instance_no"]}) == check_result.PASSED
    assert server_ip_check.scan_resource_conf({"server_instance_no": ["ncloud_server.web01.instance_no"]}) == check_result.FAILED


def test_lb_mon_nginx_tinyproxy_prometheus_sshd_and_scripts() -> None:
    lb_dir = NCP_DEPLOY_DIR / "lb-mon"

    # Nginx TLS, 80->443 redirect, least_conn, /metrics 403, 5s cache updating-only, next_upstream
    nginx_conf = (lb_dir / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert "return 301 https://$host$request_uri;" in nginx_conf
    assert "least_conn;" in nginx_conf
    assert "10.30.2.11:8000" in nginx_conf
    assert "10.30.2.12:8000" in nginx_conf
    assert re.search(r"location\s*=\s*/metrics\s*\{[^}]*deny all;[^}]*return 403;", nginx_conf, re.DOTALL)
    assert "proxy_cache_valid 200 5s;" in nginx_conf
    assert "proxy_cache_lock on;" in nginx_conf
    assert "proxy_cache_use_stale updating;" in nginx_conf
    assert "proxy_next_upstream error timeout" in nginx_conf

    # tinyproxy binds 10.30.1.10:8888 with allowlist + FilterDefaultDeny Yes
    tiny_conf = (lb_dir / "tinyproxy" / "tinyproxy.conf").read_text(encoding="utf-8")
    assert "Listen 10.30.1.10" in tiny_conf
    assert "Port 8888" in tiny_conf
    assert "Allow 10.30.2.11" in tiny_conf and "Allow 10.30.2.12" in tiny_conf
    assert "FilterDefaultDeny Yes" in tiny_conf
    allowlist = (lb_dir / "tinyproxy" / "allowlist.txt").read_text(encoding="utf-8")
    assert "korea\\.kr" in allowlist and "discord\\.com" in allowlist

    # Prometheus alerts filter ext4|xfs and / or /var/backups/waralarm_jail/incoming at 70% / 85%
    prom_yml = (lb_dir / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    assert "10.30.2.11:8000" in prom_yml and "10.30.2.12:8000" in prom_yml
    assert "alertmanager:9093" in prom_yml
    alerts_yml = (lb_dir / "prometheus" / "alerts.yml").read_text(encoding="utf-8")
    assert 'fstype=~"ext4|xfs"' in alerts_yml
    assert 'mountpoint=~"/|/var/backups/waralarm_jail/incoming"' in alerts_yml
    assert "> 70" in alerts_yml and "> 85" in alerts_yml

    # OpenSSH Chroot Match User + Address
    sshd_conf = (lb_dir / "sshd" / "99-waralarm-sftp.conf").read_text(encoding="utf-8")
    assert "Match User waralarm-backup Address 10.30.2.12" in sshd_conf
    assert "ChrootDirectory /var/backups/waralarm_jail" in sshd_conf
    assert "ForceCommand internal-sftp" in sshd_conf

    # Archive & restore staging scripts enforce flock, strict regex, df <= 85% rollback, 4-way check
    arch_sh = (lb_dir / "scripts" / "waralarm-archive.sh").read_text(encoding="utf-8")
    assert "flock -n" in arch_sh
    assert "^war_alarm_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$" in arch_sh
    assert "MAX_ROOT_USED_PCT=85" in arch_sh
    assert ".staging_" in arch_sh
    assert "MIN_ARCHIVE_COUNT=5" in arch_sh
    assert "RETENTION_DAYS=14" in arch_sh

    stage_sh = (lb_dir / "scripts" / "waralarm-stage-restore.sh").read_text(encoding="utf-8")
    assert "--stage)" in stage_sh and "--cleanup)" in stage_sh
    assert "chmod 0440" in stage_sh
    assert "MAX_ROOT_USED_PCT=85" in stage_sh

    boot_lb = (lb_dir / "scripts" / "bootstrap-lb-mon.sh").read_text(encoding="utf-8")
    assert "nodev,nosuid,noexec" in boot_lb
    assert "DOCKER-USER" in boot_lb
    assert "169.254.0.0/16 -j DROP" in boot_lb
    assert "172.30.88.0/24" in boot_lb and "172.30.10.0/24 -j DROP" in boot_lb

    lb_compose = (lb_dir / "docker-compose.yml").read_text(encoding="utf-8")
    assert "tinyproxy_egress:" in lb_compose and "lb_mon_internal:" in lb_compose
    assert "172.30.88.0/24" in lb_compose and "172.30.10.0/24" in lb_compose

    lb_apt_cfg = (lb_dir / "apt" / "99waralarm-proxy").read_text(encoding="utf-8")
    assert 'Acquire::http::Proxy::repo.ncloud.com "DIRECT";' in lb_apt_cfg
    assert "http://10.30.1.10:8888" in lb_apt_cfg


def test_private_hosts_compose_apt_no_proxy_and_shell_syntax() -> None:
    for host, boot_name in (("web01", "bootstrap-web01.sh"), ("web02-data", "bootstrap-web02-data.sh")):
        hdir = NCP_DEPLOY_DIR / host
        apt_cfg = (hdir / "apt" / "99waralarm-proxy").read_text(encoding="utf-8")
        assert 'Acquire::http::Proxy::repo.ncloud.com "DIRECT";' in apt_cfg
        assert "http://10.30.1.10:8888" in apt_cfg

        boot_sh = (hdir / "scripts" / boot_name).read_text(encoding="utf-8")
        assert "169.254.169.254" not in boot_sh
        assert "169.254.0.0/16 -j DROP" in boot_sh

        compose_text = (hdir / "docker-compose.yml").read_text(encoding="utf-8")
        assert f"NO_PROXY: {EXPECTED_NO_PROXY}" in compose_text
        assert "HTTP_PROXY: http://10.30.1.10:8888" in compose_text

        env_text = (hdir / ".env.example").read_text(encoding="utf-8")
        assert f"NO_PROXY={EXPECTED_NO_PROXY}" in env_text

    web02_compose = (NCP_DEPLOY_DIR / "web02-data" / "docker-compose.yml").read_text(encoding="utf-8")
    assert web02_compose.count('["alembic", "upgrade", "head"]') == 1
    assert '10.30.2.12:5432:5432' in web02_compose
    assert '10.30.2.12:8000:8000' in web02_compose
    assert '10.30.2.12:9100:9100' in web02_compose

    web01_compose = (NCP_DEPLOY_DIR / "web01" / "docker-compose.yml").read_text(encoding="utf-8")
    assert '10.30.2.11:8000:8000' in web01_compose
    assert '10.30.2.11:6379:6379' in web01_compose
    assert '10.30.2.11:9100:9100' in web01_compose

    # Validate bash -n on all NCP shell scripts
    scripts = sorted(NCP_DEPLOY_DIR.glob("*/scripts/*.sh"))
    assert len(scripts) == 5
    for script in scripts:
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"bash -n failed for {script}: {proc.stderr}"


def test_infra_ci_workflow_contains_all_required_gates() -> None:
    ci_path = ROOT / ".github" / "workflows" / "infra-ci.yml"
    assert ci_path.is_file()
    ci_text = ci_path.read_text(encoding="utf-8")
    for token in (
        "concurrency:",
        "1.11.4",
        "terraform fmt -check",
        "terraform validate",
        "tflint",
        "checkov",
        "docker compose",
        "gitleaks",
        "pytest",
    ):
        assert token in ci_text, f"CI workflow missing required check: {token}"


def test_no_unwanted_plaintext_secrets_in_new_stage3_files() -> None:
    secret_patterns = (
        re.compile(r"BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY"),
        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"(?i)ncloud_secret_key\s*=\s*\"[A-Za-z0-9/+]{32,}\""),
    )
    scan_roots = [TERRAFORM_NCP_DIR, NCP_DEPLOY_DIR, ROOT / ".github"]
    ignored_dirs = {".terraform", "__pycache__"}
    for base in scan_roots:
        for path in base.rglob("*"):
            if not path.is_file() or any(part in ignored_dirs for part in path.parts):
                continue
            if path.suffix in {".pyc"}:
                continue
            content = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                assert not pat.search(content), f"Potential secret literal found in {path}"
