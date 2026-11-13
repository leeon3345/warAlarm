variable "ncloud_access_key" {
  type        = string
  description = "NCP API Access Key (provide via TF_VAR_ncloud_access_key or terraform.tfvars, never commit)."
  sensitive   = true
}

variable "ncloud_secret_key" {
  type        = string
  description = "NCP API Secret Key (provide via TF_VAR_ncloud_secret_key or terraform.tfvars, never commit)."
  sensitive   = true
}

variable "admin_ssh_cidr" {
  type        = string
  description = "Operator SSH CIDR /32 allowed to reach vm-lb-mon:22. Must not be 0.0.0.0/0 or ::/0."
  sensitive   = true

  validation {
    condition = (
      can(cidrhost(var.admin_ssh_cidr, 0)) &&
      var.admin_ssh_cidr != "0.0.0.0/0" &&
      var.admin_ssh_cidr != "::/0" &&
      !endswith(var.admin_ssh_cidr, "/0")
    )
    error_message = "admin_ssh_cidr must be a bounded non-zero CIDR block (never 0.0.0.0/0 or ::/0)."
  }
}

variable "login_key_name" {
  type        = string
  description = "Name of a pre-created NCP SSH login key (created out-of-band in NCP Console/CLI; private key never stored in Terraform state)."

  validation {
    condition     = length(trimspace(var.login_key_name)) > 0
    error_message = "login_key_name must be a non-empty pre-existing NCP login key name."
  }
}

variable "project_name" {
  type        = string
  description = "Resource naming prefix."
  default     = "waralarm"
}

variable "region" {
  type        = string
  description = "NCP region code."
  default     = "KR"

  validation {
    condition     = var.region == "KR"
    error_message = "Region must be KR for Stage 3 NCP deployment."
  }
}

variable "zone" {
  type        = string
  description = "NCP availability zone (must match across subnet, server, and KVM block storage)."
  default     = "KR-2"

  validation {
    condition     = contains(["KR-1", "KR-2"], var.zone)
    error_message = "Zone must be KR-1 or KR-2."
  }
}

variable "vpc_cidr" {
  type        = string
  description = "VPC IPv4 CIDR block."
  default     = "10.30.0.0/16"

  validation {
    condition     = var.vpc_cidr == "10.30.0.0/16"
    error_message = "VPC CIDR must remain 10.30.0.0/16 to match fixed VM private IPs and NACL rules."
  }
}

variable "public_subnet_cidr" {
  type        = string
  description = "Public subnet CIDR block."
  default     = "10.30.1.0/24"
}

variable "private_subnet_cidr" {
  type        = string
  description = "Private subnet CIDR block (isolated, no IGW/NATGW route)."
  default     = "10.30.2.0/24"
}

variable "lb_mon_private_ip" {
  type        = string
  description = "Fixed private IP for vm-lb-mon."
  default     = "10.30.1.10"
}

variable "web01_private_ip" {
  type        = string
  description = "Fixed private IP for vm-web01."
  default     = "10.30.2.11"
}

variable "web02_data_private_ip" {
  type        = string
  description = "Fixed private IP for vm-web02-data."
  default     = "10.30.2.12"
}

variable "ncp_repo_ips" {
  type        = list(string)
  description = "CIDR list for NCP internal package mirror repo.ncloud.com."
  default     = ["169.254.1.5/32", "169.254.80.160/32"]

  validation {
    condition     = length(var.ncp_repo_ips) >= 1 && length(var.ncp_repo_ips) <= 5
    error_message = "ncp_repo_ips must contain 1..5 CIDRs to stay within NACL rule limits."
  }
}

variable "kvm_server_image_name" {
  type        = string
  description = "KVM base OS image name in NCP KR region."
  default     = "ubuntu-24.04-base"
}

variable "lb_mon_server_spec" {
  type        = string
  description = "KVM server spec for vm-lb-mon (c2-g3: 2 vCPU / 4 GB)."
  default     = "c2-g3"

  validation {
    condition     = contains(["c2-g3", "s2-g3"], var.lb_mon_server_spec)
    error_message = "Only g3 KVM server specs c2-g3 or s2-g3 are permitted."
  }
}

variable "web01_server_spec" {
  type        = string
  description = "KVM server spec for vm-web01 (c2-g3: 2 vCPU / 4 GB)."
  default     = "c2-g3"

  validation {
    condition     = contains(["c2-g3", "s2-g3"], var.web01_server_spec)
    error_message = "Only g3 KVM server specs c2-g3 or s2-g3 are permitted."
  }
}

variable "web02_data_server_spec" {
  type        = string
  description = "KVM server spec for vm-web02-data (s2-g3: 2 vCPU / 8 GB)."
  default     = "s2-g3"

  validation {
    condition     = contains(["c2-g3", "s2-g3"], var.web02_data_server_spec)
    error_message = "Only g3 KVM server specs c2-g3 or s2-g3 are permitted."
  }
}

variable "lb_mon_root_gb" {
  type        = number
  description = "Root CB1 disk size in GB for vm-lb-mon."
  default     = 30

  validation {
    condition     = var.lb_mon_root_gb == 30
    error_message = "vm-lb-mon root disk must be 30 GB to preserve the 100 GB CB1 budget."
  }
}

variable "lb_mon_backup_gb" {
  type        = number
  description = "Dedicated CB1 block storage size in GB mounted at /var/backups/waralarm_jail/incoming."
  default     = 10

  validation {
    condition     = var.lb_mon_backup_gb == 10
    error_message = "vm-lb-mon backup volume must be 10 GB CB1."
  }
}

variable "web01_root_gb" {
  type        = number
  description = "Root CB1 disk size in GB for vm-web01."
  default     = 20

  validation {
    condition     = var.web01_root_gb == 20
    error_message = "vm-web01 root disk must be 20 GB to preserve the 100 GB CB1 budget."
  }
}

variable "web02_data_root_gb" {
  type        = number
  description = "Root CB1 disk size in GB for vm-web02-data."
  default     = 40

  validation {
    condition     = var.web02_data_root_gb == 40
    error_message = "vm-web02-data root disk must be 40 GB to preserve the 100 GB CB1 budget."
  }
}
