terraform {
  required_version = ">= 1.11.0, < 2.0.0"

  # Partial S3 backend for encrypted NCP Object Storage remote state with S3 native locking (use_lockfile = true).
  # Initialize with: terraform init -backend-config=backend.hcl
  # See terraform/backend.hcl.example for encryption, access control, and locking guidance.
  # CI static checks run `terraform init -backend=false`.
  backend "s3" {}

  required_providers {
    # base_block_storage_size added in v4.0.6; base_block_storage_volume_type added in v4.0.7.
    ncloud = {
      source  = "NaverCloudPlatform/ncloud"
      version = ">= 4.0.7, < 5.0.0"
    }
  }
}

provider "ncloud" {
  access_key  = var.ncloud_access_key
  secret_key  = var.ncloud_secret_key
  region      = var.region
  site        = "PUBLIC"
  support_vpc = true
}
