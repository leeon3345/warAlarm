# ==============================================================================
# WAR-ALARM - Terraform outputs (T12)
# Only non-secret identifiers are exported. No credentials or CIDRs are output.
# ==============================================================================

output "instance_id" {
  description = "OCID of the WAR-ALARM application VM."
  value       = oci_core_instance.app.id
}

output "instance_public_ip" {
  description = "Public IPv4 address of the VM (SSH from admin CIDR only)."
  value       = oci_core_instance.app.public_ip
}

output "instance_shape_summary" {
  description = "Effective compute sizing of the VM."
  value       = "${var.instance_shape} / ${var.instance_ocpus} OCPU / ${var.instance_memory_gbs} GB"
}

output "allowed_ingress_ports" {
  description = "Inbound TCP ports opened by the security list (5432/5433/8000 are never opened)."
  value       = local.allowed_ingress_ports
}

output "ssh_tunnel_hint" {
  description = "Example SSH local port-forward for operator access to the loopback-bound API."
  value       = "ssh -L 8000:127.0.0.1:8000 ubuntu@${oci_core_instance.app.public_ip}"
}
