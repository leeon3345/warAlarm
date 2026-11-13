"""Checkov custom policies: NACL explicit DROP rules (197-199), single Public IP, and CB1 server caps."""

from __future__ import annotations

from typing import Any

from checkov.common.models.enums import CheckCategories, CheckResult
from checkov.terraform.checks.resource.base_resource_check import BaseResourceCheck

REQUIRED_DROPS = {
    (197, "TCP", "1-65535"),
    (198, "UDP", "1-65535"),
    (199, "ICMP", ""),
}


def _unwrap(value: Any) -> Any:
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


# Maximum iterations permitted by variables.tf `var.ncp_repo_ips` validation (`length <= 5`).
MAX_REPO_IP_DYNAMIC_EXPANSION = 5


def _count_effective_rules(
    direction_rules: list[dict[str, Any]],
    *,
    dynamic_multiplier: int = MAX_REPO_IP_DYNAMIC_EXPANSION,
) -> int:
    """Count static/evaluated rules plus worst-case bounded unrendered dynamic templates.

    Checkov appends identical unrendered dynamic-block stubs across parser passes;
    deduplicating identical non-integer priority templates avoids bogus Checkov AST bloat,
    while multiplying each distinct dynamic template by `dynamic_multiplier` (matching
    `variables.tf` max repo IP bound 5) catches >40 rule growth even before runtime evaluation.
    """
    static_or_evaluated = 0
    seen_dynamic_templates: set[tuple[str, str, str, str, str]] = set()
    for rule in direction_rules:
        raw_prio = _unwrap(rule.get("priority", ""))
        if isinstance(raw_prio, int) or (isinstance(raw_prio, str) and raw_prio.strip().isdigit()):
            static_or_evaluated += 1
            continue
        sig = (
            str(raw_prio),
            str(_unwrap(rule.get("protocol", ""))),
            str(_unwrap(rule.get("rule_action", ""))),
            str(_unwrap(rule.get("ip_block", ""))),
            str(_unwrap(rule.get("port_range", ""))),
        )
        seen_dynamic_templates.add(sig)
    return static_or_evaluated + (len(seen_dynamic_templates) * dynamic_multiplier)


class NcpNaclExplicitDropsAndRuleLimit(BaseResourceCheck):
    def __init__(self) -> None:
        name = "Ensure every NCP Network ACL defines explicit 197/198/199 DROP rules and stays within 40 rules"
        id = "CKV_NCP_WARALARM_2"
        supported_resources = ("ncloud_network_acl_rule",)
        categories = (CheckCategories.NETWORKING,)
        super().__init__(
            name=name,
            id=id,
            categories=categories,
            supported_resources=supported_resources,
        )

    def scan_resource_conf(self, conf: dict[str, Any]) -> CheckResult:
        inbound = [r for r in conf.get("inbound", []) if isinstance(r, dict)]
        outbound = [r for r in conf.get("outbound", []) if isinstance(r, dict)]
        if _count_effective_rules(inbound) + _count_effective_rules(outbound) > 40:
            return CheckResult.FAILED

        for direction_rules in (inbound, outbound):
            found_drops: set[tuple[int, str, str]] = set()
            for rule in direction_rules:
                action = str(_unwrap(rule.get("rule_action", ""))).upper()
                if action != "DROP":
                    continue
                try:
                    prio = int(_unwrap(rule.get("priority", 0)))
                except (TypeError, ValueError):
                    continue
                proto = str(_unwrap(rule.get("protocol", ""))).upper()
                ports = str(_unwrap(rule.get("port_range", ""))).strip()
                found_drops.add((prio, proto, ports))
            if not REQUIRED_DROPS.issubset(found_drops):
                return CheckResult.FAILED
        return CheckResult.PASSED


class NcpServerSpecAndPublicIpGuard(BaseResourceCheck):
    def __init__(self) -> None:
        name = "Ensure NCP servers use CB1 root storage <= 40 GB and Public IPs bind only to lb_mon"
        id = "CKV_NCP_WARALARM_3"
        supported_resources = ("ncloud_server", "ncloud_public_ip")
        categories = (CheckCategories.GENERAL_SECURITY,)
        super().__init__(
            name=name,
            id=id,
            categories=categories,
            supported_resources=supported_resources,
        )

    def scan_resource_conf(self, conf: dict[str, Any]) -> CheckResult:
        if "server_instance_no" in conf and "base_block_storage_size" not in conf:
            target = str(_unwrap(conf.get("server_instance_no", "")))
            if "web01" in target or "web02" in target:
                return CheckResult.FAILED
            if "lb_mon" not in target:
                return CheckResult.FAILED
            return CheckResult.PASSED

        vol_type = str(_unwrap(conf.get("base_block_storage_volume_type", ""))).strip()
        if vol_type and vol_type != "CB1":
            return CheckResult.FAILED
        raw_size = _unwrap(conf.get("base_block_storage_size"))
        if isinstance(raw_size, int) and raw_size > 40:
            return CheckResult.FAILED
        return CheckResult.PASSED


check_nacl_drops = NcpNaclExplicitDropsAndRuleLimit()
check_server_and_public_ip = NcpServerSpecAndPublicIpGuard()
