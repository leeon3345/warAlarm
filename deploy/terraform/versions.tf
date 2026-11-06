# ==============================================================================
# WAR-ALARM - Terraform version & provider constraints (T12)
#
# Declarative IaC template for a single Ubuntu VM on Oracle Cloud (A1 Flex).
# Reference: wiki/PROJECT_GUIDELINE.md Sections 2.1, 8.2, 9.3, 14.1(7)
#
# SAFETY NOTICE:
# - `terraform apply` / `terraform destroy` MUST only be run after explicit user
#   approval (PROJECT_GUIDELINE.md 14.1-7, 14.3).
# - Terraform manages infrastructure ONLY. It does NOT migrate database data.
#   Data is restored from encrypted offsite backups (OPERATIONS.md runbook).
# - State files contain sensitive values. Never commit *.tfstate or *.tfvars.
# ==============================================================================

terraform {
  required_version = ">= 1.5.0"

  required_providers {
    oci = {
      source  = "oracle/oci"
      version = ">= 5.0.0, < 7.0.0"
    }
  }
}

provider "oci" {
  tenancy_ocid     = var.tenancy_ocid
  user_ocid        = var.user_ocid
  fingerprint      = var.api_key_fingerprint
  private_key_path = var.api_private_key_path
  region           = var.region
}
