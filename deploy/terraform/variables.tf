# ==============================================================================
# WAR-ALARM - Terraform input variables (T12)
#
# All sensitive variables are declared WITHOUT default values and with
# `sensitive = true`. Supply them via environment variables (TF_VAR_<name>) or
# an untracked *.tfvars file. Never commit real values.
# ==============================================================================

# ------------------------------------------------------------------------------
# 1. Provider authentication (sensitive, no defaults)
# ------------------------------------------------------------------------------
variable "tenancy_ocid" {
  description = "OCI tenancy OCID."
  type        = string
  sensitive   = true
}

variable "user_ocid" {
  description = "OCI API user OCID."
  type        = string
  sensitive   = true
}

variable "api_key_fingerprint" {
  description = "Fingerprint of the OCI API signing key."
  type        = string
  sensitive   = true
}

variable "api_private_key_path" {
  description = "Local filesystem path to the OCI API signing private key (PEM)."
  type        = string
  sensitive   = true
}

variable "compartment_ocid" {
  description = "Compartment OCID in which all WAR-ALARM resources are created."
  type        = string
  sensitive   = true
}

variable "ssh_public_key" {
  description = "OpenSSH public key installed for the default 'ubuntu' user."
  type        = string
  sensitive   = true
}

variable "admin_ssh_cidr" {
  description = "Administrator CIDR allowed to reach SSH(22) and optional HTTPS(443). Must be a narrow CIDR, never 0.0.0.0/0."
  type        = string
  sensitive   = true

  validation {
    condition     = can(cidrhost(var.admin_ssh_cidr, 0)) && var.admin_ssh_cidr != "0.0.0.0/0" && var.admin_ssh_cidr != "::/0"
    error_message = "admin_ssh_cidr must be a valid, restricted CIDR (0.0.0.0/0 and ::/0 are forbidden)."
  }
}

# ------------------------------------------------------------------------------
# 2. Region & placement (non-sensitive)
# ------------------------------------------------------------------------------
variable "region" {
  description = "OCI region identifier (e.g. ap-chuncheon-1)."
  type        = string
}

variable "availability_domain_index" {
  description = "Zero-based index into the tenancy availability domain list."
  type        = number
  default     = 0
}

variable "name_prefix" {
  description = "Prefix applied to all resource display names."
  type        = string
  default     = "war-alarm"
}

# ------------------------------------------------------------------------------
# 3. Compute sizing (PROJECT_GUIDELINE.md 2.1: 1 OCPU / ~6 GB RAM single VM)
# ------------------------------------------------------------------------------
variable "instance_shape" {
  description = "Compute shape. Oracle Cloud Ampere A1 Flex by default."
  type        = string
  default     = "VM.Standard.A1.Flex"
}

variable "instance_ocpus" {
  description = "OCPU count. Conservative baseline is 1 OCPU."
  type        = number
  default     = 1

  validation {
    condition     = var.instance_ocpus >= 1 && var.instance_ocpus <= 4
    error_message = "instance_ocpus must be between 1 and 4."
  }
}

variable "instance_memory_gbs" {
  description = "Memory in GB. Conservative baseline is 6 GB (Compose budget 4096 MB + host OS)."
  type        = number
  default     = 6

  validation {
    condition     = var.instance_memory_gbs >= 6 && var.instance_memory_gbs <= 24
    error_message = "instance_memory_gbs must be at least 6 GB (Compose steady-state budget is 4096 MB) and at most 24 GB."
  }
}

variable "ubuntu_version" {
  description = "Canonical Ubuntu image version."
  type        = string
  default     = "22.04"
}

variable "boot_volume_size_gbs" {
  description = "Boot volume size in GB (PostgreSQL data, local backups, images)."
  type        = number
  default     = 50

  validation {
    condition     = var.boot_volume_size_gbs >= 50
    error_message = "boot_volume_size_gbs must be at least 50 GB (OCI minimum)."
  }
}

# ------------------------------------------------------------------------------
# 4. Network
# ------------------------------------------------------------------------------
variable "vcn_cidr" {
  description = "CIDR block of the dedicated VCN."
  type        = string
  default     = "10.20.0.0/16"
}

variable "subnet_cidr" {
  description = "CIDR block of the public subnet hosting the VM."
  type        = string
  default     = "10.20.1.0/24"
}

variable "enable_https_ingress" {
  description = "Open TCP 443 for a host reverse proxy (Nginx/Caddy) that fronts the loopback-bound API. Disabled by default."
  type        = bool
  default     = false
}

variable "https_allowed_cidr" {
  description = "CIDR allowed to reach HTTPS(443) when enabled. Defaults to admin_ssh_cidr when null."
  type        = string
  default     = null
}
