"""Checkov custom policy: forbid 0.0.0.0/0 or ::/0 ingress to SSH and internal service ports."""

from __future__ import annotations

from typing import Any

from checkov.common.models.enums import CheckCategories, CheckResult
from checkov.terraform.checks.resource.base_resource_check import BaseResourceCheck

RESTRICTED_PORTS = frozenset({"22", "5432", "6379", "8000", "8888", "9100", "1-65535"})
OPEN_CIDRS = frozenset({"0.0.0.0/0", "::/0"})


def _unwrap(value: Any) -> Any:
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


class NcpNoOpenAdminOrInternalPorts(BaseResourceCheck):
    def __init__(self) -> None:
        name = "Ensure NCP NACL and ACG inbound ALLOW rules never expose SSH or internal ports to 0.0.0.0/0 or ::/0"
        id = "CKV_NCP_WARALARM_1"
        supported_resources = (
            "ncloud_access_control_group_rule",
            "ncloud_network_acl_rule",
        )
        categories = (CheckCategories.NETWORKING,)
        super().__init__(
            name=name,
            id=id,
            categories=categories,
            supported_resources=supported_resources,
        )

    def scan_resource_conf(self, conf: dict[str, Any]) -> CheckResult:
        inbound_rules = conf.get("inbound", [])
        if not isinstance(inbound_rules, list):
            return CheckResult.PASSED

        for rule in inbound_rules:
            if not isinstance(rule, dict):
                continue
            action = str(_unwrap(rule.get("rule_action", "ALLOW"))).upper()
            if action != "ALLOW":
                continue
            ip_block = str(_unwrap(rule.get("ip_block", ""))).strip()
            port_range = str(_unwrap(rule.get("port_range", ""))).strip()
            if ip_block in OPEN_CIDRS and port_range in RESTRICTED_PORTS:
                return CheckResult.FAILED
        return CheckResult.PASSED


check = NcpNoOpenAdminOrInternalPorts()
