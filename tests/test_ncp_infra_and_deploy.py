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
    assert "stream\\.aisstream\\.io" in allowlist
    assert "gateway\\.api\\.globalfishingwatch\\.org" in allowlist
    assert "nasstatus\\.faa\\.gov" in allowlist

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
    assert "${NGINX_CONF_PATH:-./nginx/nginx.conf}:/etc/nginx/nginx.conf:ro" in lb_compose
    assert (
        "vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"
        in lb_compose
    )

    baseline_nginx = (lb_dir / "nginx" / "nginx.baseline.conf").read_text(encoding="utf-8")
    assert "proxy_cache off;" in baseline_nginx
    assert 'add_header X-Cache-Status "OFF" always;' in baseline_nginx
    assert "proxy_cache_path" not in baseline_nginx

    k6_script = (ROOT / "scripts" / "loadtest" / "k6_waralarm_loadtest.js").read_text(encoding="utf-8")
    assert '(__ENV.INSECURE_SKIP_TLS_VERIFY || "false").toLowerCase() === "true"' in k6_script
    assert "FAULT_STOPPED_EPOCH_MS" in k6_script
    assert "[FAILOVER_PROBE]" in k6_script
    assert "probeStartMs >= FAULT_STOPPED_EPOCH_MS" in k6_script
    assert "waralarm_baseline_cache_leak_total" in k6_script
    assert "waralarm_nginx_replayed_response_total" in k6_script
    assert "waralarm_redis_cache_upstream_hit_total" in k6_script
    assert "waralarm_redis_cache_upstream_miss_total" in k6_script
    assert "if (!isNginxCacheReplay)" in k6_script
    assert "waralarm_failover_rto_ms" in k6_script
    assert "waralarm_failover_degraded_probes_total" in k6_script
    assert "waralarm_failover_fault_to_first_ok_ms" in k6_script
    assert "waralarm_failover_fault_to_stabilized_confirmed_ms" in k6_script
    assert "[FAILOVER_HTTP_FAILURE]" in k6_script
    assert "zero_downtime_stabilized" in k6_script
    assert "waralarm_failover_cached_leak_total" in k6_script

    runner_script_path = ROOT / "scripts" / "loadtest" / "run_ncp_benchmark.sh"
    assert runner_script_path.is_file()
    runner_script = runner_script_path.read_text(encoding="utf-8")
    for token in (
        "ROLLBACK_CACHE_ON_FAIL",
        "ROLLBACK_CACHE_ON_TO_BASELINE",
        "report_cluster_state_diagnostic",
        "prom_query_range",
        "prom_failover_poll_timeline.jsonl",
        "probe_start_epoch_ms",
        "fault_done_to_first_ok_ms",
        "fault_done_to_stabilized_confirmed_ms",
        "zero_downtime_transition",
        "pre_fault_failed_requests",
        "fault_window_failed_requests",
        "during_stop_degraded_probe_count",
        "post_stop_degraded_probe_count",
        "measurement_resolution",
        "requests_delta_by_instance",
        "mean_rps_by_instance",
        "10.30.2.11",
        "10.30.2.12",
        "${api_bind_ip}:8000/api/v1/map/incidents",
        "verify_container_state",
        "verify_http_probes",
        "waralarm_lb_nginx",
        "waralarm_web01_api",
        "waralarm_web02_api",
        "war_alarm_map_cache_requests_total",
        "war_alarm_http_requests_total",
        "WarAlarmApiDown",
        "failover_drill_summary.json",
    ):
        assert token in runner_script, f"run_ncp_benchmark.sh missing token: {token}"
    runner_syntax = subprocess.run(["bash", "-n", str(runner_script_path)], capture_output=True, text=True, check=False)
    assert runner_syntax.returncode == 0, f"bash -n failed for {runner_script_path}: {runner_syntax.stderr}"

    lb_apt_cfg = (lb_dir / "apt" / "99waralarm-proxy").read_text(encoding="utf-8")
    assert 'Acquire::http::Proxy::repo.ncloud.com "DIRECT";' in lb_apt_cfg
    assert "http://10.30.1.10:8888" in lb_apt_cfg


def test_run_ncp_benchmark_switch_baseline_rolls_back_on_partial_failure(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh_calls.log"
    ssh_stub = bin_dir / "ssh"
    ssh_stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
log_file="{ssh_log}"
args="$*"
echo "$args" >> "$log_file"

# Simulate mid-transition failure on vm-web02-data while switching to baseline
if [[ "$args" == *"ubuntu@10.30.2.12"* && "$args" == *"WAR_ALARM_REDIS_CACHE_ENABLED=false"* ]]; then
  exit 1
fi

if [[ "$args" == *"docker inspect"* ]]; then
  if [[ "$args" == *"waralarm_lb_nginx"* ]]; then
    echo "true|/opt/waralarm/deploy/ncp/lb-mon/nginx/nginx.conf"
  else
    printf 'true\\nWAR_ALARM_REDIS_CACHE_ENABLED=true\\n'
  fi
  exit 0
fi

if [[ "$args" == *"/api/v1/map/incidents"* ]]; then
  printf 'HTTP/1.1 200 OK\\r\\nX-Redis-Cache: miss\\r\\n\\r\\n'
  exit 0
fi

exit 0
""",
        encoding="utf-8",
    )
    ssh_stub.chmod(0o755)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf 'HTTP/1.1 200 OK\\r\\nX-Cache-Status: MISS\\r\\nX-Redis-Cache: miss\\r\\n\\r\\n'
""",
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["BASE_URL"] = "https://waralarm.example.test"
    env["LB_MON_SSH"] = "ubuntu@203.0.113.10"
    env["EVIDENCE_DIR"] = str(tmp_path / "evidence")
    env["VERIFY_HTTP_PROBES"] = "3"
    # Even when KEEP_BASELINE=true, a failed switch must roll back rather than keep partial state
    env["KEEP_BASELINE"] = "true"

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "loadtest" / "run_ncp_benchmark.sh"), "switch", "baseline"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "ERROR: automatic cache_on restore failed" not in proc.stderr
    calls = ssh_log.read_text(encoding="utf-8")
    assert "WAR_ALARM_REDIS_CACHE_ENABLED=false" in calls
    assert "WAR_ALARM_REDIS_CACHE_ENABLED=true" in calls
    assert "NGINX_CONF_PATH=./nginx/nginx.conf" in calls
    assert "10.30.2.11:8000/api/v1/map/incidents" in calls
    assert "10.30.2.12:8000/api/v1/map/incidents" in calls


def test_run_ncp_benchmark_failover_excludes_pre_stop_probes_and_extracts_prom_timelines(tmp_path: Path) -> None:
    import json

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    evidence_dir = tmp_path / "evidence"
    marker_file = tmp_path / "fault_done_ms.txt"

    # Fake ssh handles container checks, docker stop (takes 0.3s and writes exact completion ms), and Prom queries
    ssh_stub = bin_dir / "ssh"
    ssh_stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
args="$*"
marker_file="{marker_file}"

if [[ "$args" == *"docker stop waralarm_web01_api"* ]]; then
  sleep 0.3
  python3 -c 'import time; print(int(time.time() * 1000))' > "${{marker_file}}.tmp"
  mv "${{marker_file}}.tmp" "$marker_file"
  exit 0
fi

if [[ "$args" == *"docker inspect"* ]]; then
  if [[ "$args" == *"waralarm_lb_nginx"* ]]; then
    echo "true|/opt/waralarm/deploy/ncp/lb-mon/nginx/nginx.conf"
  else
    printf 'true\\nWAR_ALARM_REDIS_CACHE_ENABLED=true\\n'
  fi
  exit 0
fi

if [[ "$args" == *"/api/v1/map/incidents"* ]]; then
  printf 'HTTP/1.1 200 OK\\r\\nX-Redis-Cache: miss\\r\\n\\r\\n'
  exit 0
fi

if [[ "$args" == *"/api/v1/query_range"* ]]; then
  if [[ "$args" == *"up%7B"* ]]; then
    echo '{{"status":"success","data":{{"resultType":"matrix","result":[{{"metric":{{"instance":"10.30.2.11:8000"}},"values":[[1700000000,"1"],[1700000025,"0"],[1700000105,"1"]]}}]}}}}'
  elif [[ "$args" == *"ALERTS"* ]]; then
    echo '{{"status":"success","data":{{"resultType":"matrix","result":[{{"metric":{{"alertname":"WarAlarmApiDown","alertstate":"pending","instance":"10.30.2.11:8000"}},"values":[[1700000025,"1"]]}},{{"metric":{{"alertname":"WarAlarmApiDown","alertstate":"firing","instance":"10.30.2.11:8000"}},"values":[[1700000085,"1"],[1700000100,"1"]]}}]}}}}'
  else
    echo '{{"status":"success","data":{{"resultType":"matrix","result":[{{"metric":{{"instance":"10.30.2.12:8000"}},"values":[[1700000030,"25.0"]]}}]}}}}'
  fi
  exit 0
fi

if [[ "$args" == *"/api/v1/query"* ]]; then
  if [[ "$args" == *"war_alarm_http_requests_total"* ]]; then
    python3 -c '
import json, os, time
now = time.time()
done = os.path.exists("{marker_file}")
v11 = 100
v12 = 100 if not done else 250
print(json.dumps({{"status":"success","data":{{"resultType":"vector","result":[
  {{"metric":{{"instance":"10.30.2.11:8000"}},"value":[now, str(v11)]}},
  {{"metric":{{"instance":"10.30.2.12:8000"}},"value":[now, str(v12)]}}
]}}}}))
'
  elif [[ "$args" == *"ALERTS"* ]]; then
    echo '{{"status":"success","data":{{"resultType":"vector","result":[{{"metric":{{"alertname":"WarAlarmApiDown","alertstate":"firing","instance":"10.30.2.11:8000"}},"value":[1700000085,"1"]}}]}}}}'
  else
    echo '{{"status":"success","data":{{"resultType":"vector","result":[{{"metric":{{"instance":"10.30.2.11:8000"}},"value":[1700000025,"0"]}},{{"metric":{{"instance":"10.30.2.12:8000"}},"value":[1700000025,"1"]}}]}}}}'
  fi
  exit 0
fi

exit 0
""",
        encoding="utf-8",
    )
    ssh_stub.chmod(0o755)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf 'HTTP/1.1 200 OK\\r\\nX-Cache-Status: MISS\\r\\nX-Redis-Cache: miss\\r\\n\\r\\n'
""",
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    # Fake k6 waits until marker_file exists (so post-stop probes strictly start AFTER fault_done_ms)
    k6_stub = bin_dir / "k6"
    k6_stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
marker_file="{marker_file}"
summary_path=""
while (( $# )); do
  if [[ "$1" == "--summary-export" ]]; then
    summary_path="$2"
    shift 2
  else
    shift
  fi
done
t_pre=$(python3 -c 'import time; print(int(time.time() * 1000) - 5000)')
# Pre-fault transient HTTP failure (must NOT flip fault-window zero_downtime_transition!)
echo "[FAILOVER_HTTP_FAILURE] {{\\"scenario\\":\\"steady_failover_load\\",\\"endpoint\\":\\"/api/v1/incidents\\",\\"req_start_epoch_ms\\":$((t_pre + 40)),\\"req_end_epoch_ms\\":$((t_pre + 50)),\\"status\\":502}}"
for i in 1 2 3 4 5; do
  echo "[FAILOVER_PROBE] {{\\"probe_start_epoch_ms\\":$((t_pre + i*100)),\\"probe_end_epoch_ms\\":$((t_pre + i*100 + 5)),\\"healthy\\":true,\\"ready_ms\\":4.0,\\"incidents_ms\\":6.0}}"
done
while [[ ! -s "$marker_file" ]]; do
  sleep 0.05
done
done_ms="$(cat "$marker_file")"
# Overlapping during-stop probe: started BEFORE fault_done_ms, completed AFTER fault_done_ms (during_stop degraded=1, excluded from post_stop!)
echo "[FAILOVER_PROBE] {{\\"probe_start_epoch_ms\\":$((done_ms - 50)),\\"probe_end_epoch_ms\\":$((done_ms + 30)),\\"healthy\\":true,\\"ready_ms\\":8.0,\\"incidents_ms\\":620.0}}"
# Emit 5 post-stop probes safely in the future of parent fault_done_epoch_ms capture
for i in 0 1 2 3 4; do
  lat=10.0
  [[ "$i" -eq 0 ]] && lat=620.0
  echo "[FAILOVER_PROBE] {{\\"probe_start_epoch_ms\\":$((done_ms + 10000 + i*200)),\\"probe_end_epoch_ms\\":$((done_ms + 10015 + i*200)),\\"healthy\\":true,\\"ready_ms\\":12.0,\\"incidents_ms\\":$lat}}"
done
cat > "$summary_path" <<'JSON'
{{"metrics":{{"waralarm_failover_failed_requests_total":{{"values":{{"count":1}}}},"waralarm_failover_degraded_probes_total":{{"values":{{"count":2}}}}}}}}
JSON
""",
        encoding="utf-8",
    )
    k6_stub.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["BASE_URL"] = "https://waralarm.example.test"
    env["LB_MON_SSH"] = "ubuntu@203.0.113.10"
    env["EVIDENCE_DIR"] = str(evidence_dir)
    env["VERIFY_HTTP_PROBES"] = "2"
    env["FAULT_WARMUP_SEC"] = "0"
    env["FAULT_HOLD_SEC"] = "0"
    env["RECOVERY_STREAK"] = "5"

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "loadtest" / "run_ncp_benchmark.sh"), "failover"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"failover drill failed: {proc.stderr}\n{proc.stdout}"
    summary = json.loads((evidence_dir / "failover_drill_summary.json").read_text(encoding="utf-8"))
    assert summary["zero_downtime_transition"] is True
    assert "장애 구간 HTTP 실패 0건" in summary["classification"]
    assert "일시 오류 1건 별도" in summary["classification"]

    failures = summary["failure_breakdown"]
    assert failures["attribution_mode"] == "per_request_timestamp"
    assert failures["total_failed_requests_k6"] == 1
    assert failures["pre_fault_failed_requests"] == 1
    assert failures["fault_window_failed_requests"] == 0

    stab = summary["post_stop_stabilization"]
    assert stab["stabilized"] is True
    assert stab["post_stop_probe_count"] == 5
    assert stab["stabilized_streak_first_ok_epoch_ms"] >= summary["fault_injection"]["fault_done_epoch_ms"]
    assert stab["stabilized_confirmed_epoch_ms"] > stab["stabilized_streak_first_ok_epoch_ms"]
    assert stab["fault_done_to_stabilized_confirmed_ms"] > stab["fault_done_to_first_ok_ms"]
    assert stab["post_stop_degraded_probe_count"] == 1
    assert stab["during_stop_degraded_probe_count"] == 1
    assert summary["prometheus"]["measurement_resolution"]["scrape_interval_sec"] == 15
    assert summary["prometheus"]["measurement_resolution"]["evaluation_interval_sec"] == 15
    assert "10.30.2.12:8000" in summary["prometheus"]["interval_deltas"]["before_to_during"]["requests_delta_by_instance"]
    assert summary["prometheus"]["up_range_transitions"]["10.30.2.11:8000"]["first_down_ts_iso"] is not None
    assert summary["prometheus"]["alert_range_timeline"]["10.30.2.11:8000"]["firing"]["first_seen_iso"] is not None
    assert len(summary["prometheus"]["poll_timeline"]) >= 1


def test_run_ncp_benchmark_switch_cache_on_failure_reports_mixed_state_diagnostic(tmp_path: Path) -> None:
    import json

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh_calls.log"
    w1_state_file = tmp_path / "w1_redis_state.txt"
    w1_state_file.write_text("false", encoding="utf-8")
    ssh_stub = bin_dir / "ssh"
    ssh_stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
log_file="{ssh_log}"
w1_state_file="{w1_state_file}"
args="$*"
echo "$args" >> "$log_file"

# Simulate vm-web01 state transition & mid-transition failure on vm-web02-data
if [[ "$args" == *"ubuntu@10.30.2.11"* && "$args" == *"WAR_ALARM_REDIS_CACHE_ENABLED=true"* ]]; then
  echo "true" > "$w1_state_file"
  exit 0
fi
if [[ "$args" == *"ubuntu@10.30.2.11"* && "$args" == *"WAR_ALARM_REDIS_CACHE_ENABLED=false"* ]]; then
  echo "false" > "$w1_state_file"
  exit 0
fi
if [[ "$args" == *"ubuntu@10.30.2.12"* && "$args" == *"WAR_ALARM_REDIS_CACHE_ENABLED=true"* ]]; then
  exit 1
fi

if [[ "$args" == *"docker inspect"* ]]; then
  if [[ "$args" == *"waralarm_lb_nginx"* ]]; then
    echo "true|/opt/waralarm/deploy/ncp/lb-mon/nginx/nginx.baseline.conf"
  elif [[ "$args" == *"ubuntu@10.30.2.11"* ]]; then
    printf 'true\\nWAR_ALARM_REDIS_CACHE_ENABLED=%s\\n' "$(cat "$w1_state_file")"
  else
    printf 'true\\nWAR_ALARM_REDIS_CACHE_ENABLED=false\\n'
  fi
  exit 0
fi

if [[ "$args" == *"/api/v1/map/incidents"* ]]; then
  printf 'HTTP/1.1 200 OK\\r\\nX-Redis-Cache: disabled\\r\\n\\r\\n'
  exit 0
fi

exit 0
""",
        encoding="utf-8",
    )
    ssh_stub.chmod(0o755)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf 'HTTP/1.1 200 OK\\r\\nX-Cache-Status: OFF\\r\\nX-Redis-Cache: disabled\\r\\n\\r\\n'
""",
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    evidence_dir = tmp_path / "evidence"
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["BASE_URL"] = "https://waralarm.example.test"
    env["LB_MON_SSH"] = "ubuntu@203.0.113.10"
    env["EVIDENCE_DIR"] = str(evidence_dir)
    env["VERIFY_HTTP_PROBES"] = "2"

    # Default policy: do NOT silently downgrade to baseline; inspect all 3 VMs & warn for manual recovery
    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "loadtest" / "run_ncp_benchmark.sh"), "switch", "cache_on"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "MANUAL RECOVERY REQUIRED" in proc.stderr
    assert "verify-state cache_on" in proc.stderr
    assert "WAR_ALARM_REDIS_CACHE_ENABLED=false" not in ssh_log.read_text(encoding="utf-8")

    diag = json.loads((evidence_dir / "cluster_state_diagnostic.json").read_text(encoding="utf-8"))
    assert diag["reason"] == "switch_cache_on_failed"
    assert diag["mixed_state_detected"] is True
    assert diag["hosts"]["vm-web01"]["mode"] == "cache_on"
    assert diag["hosts"]["vm-web02-data"]["mode"] == "baseline"
    assert diag["hosts"]["vm-lb-mon"]["mode"] == "baseline"

    # Opt-in bidirectional rollback policy: ROLLBACK_CACHE_ON_TO_BASELINE=true
    ssh_log.unlink()
    w1_state_file.write_text("false", encoding="utf-8")
    env["ROLLBACK_CACHE_ON_TO_BASELINE"] = "true"
    proc_rb = subprocess.run(
        ["bash", str(ROOT / "scripts" / "loadtest" / "run_ncp_benchmark.sh"), "switch", "cache_on"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rb.returncode != 0
    assert "ERROR: automatic rollback to baseline failed" not in proc_rb.stderr
    rb_calls = ssh_log.read_text(encoding="utf-8")
    assert "WAR_ALARM_REDIS_CACHE_ENABLED=false" in rb_calls
    assert "NGINX_CONF_PATH=./nginx/nginx.baseline.conf" in rb_calls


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
    assert 'WAR_ALARM_REDIS_CACHE_ENABLED: "${WAR_ALARM_REDIS_CACHE_ENABLED:-true}"' in web02_compose
    assert '10.30.2.12:5432:5432' in web02_compose
    assert '10.30.2.12:8000:8000' in web02_compose
    assert '10.30.2.12:9100:9100' in web02_compose

    web01_compose = (NCP_DEPLOY_DIR / "web01" / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'WAR_ALARM_REDIS_CACHE_ENABLED: "${WAR_ALARM_REDIS_CACHE_ENABLED:-true}"' in web01_compose
    assert '10.30.2.11:8000:8000' in web01_compose
    assert '10.30.2.11:6379:6379' in web01_compose
    assert '10.30.2.11:9100:9100' in web01_compose

    # Validate bash -n on all NCP shell scripts
    scripts = sorted(NCP_DEPLOY_DIR.glob("*/scripts/*.sh"))
    assert len(scripts) == 7  # lb: bootstrap/archive/stage-restore, web01: bootstrap, web02: bootstrap/measure-backup/measure-drill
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
        "external_checks_dirs: terraform/policies",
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
