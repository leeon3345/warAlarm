# ==============================================================================
# WAR-ALARM - Single VM infrastructure on Oracle Cloud A1 Flex (T12)
#
# Topology (PROJECT_GUIDELINE.md 2.1 / 8.1 / 8.2):
#   VCN -> Internet Gateway -> Public Subnet -> 1x Ubuntu VM (1 OCPU / 6 GB)
#
# Network exposure policy (Section 8.2):
#   - Ingress: SSH(22) from var.admin_ssh_cidr only, optional HTTPS(443).
#   - PostgreSQL (5432), drill PostgreSQL (5433) and the API (8000) are NEVER
#     opened to the internet. They are bound to 127.0.0.1 inside the VM by
#     deploy/docker-compose.yml and only reachable via SSH tunnel / reverse proxy.
#   - Egress: unrestricted (HTTPS collection, heartbeat, notification, SFTP backup).
#
# Terraform does not transfer database data. After provisioning, follow the
# wiki/OPERATIONS.md runbook (Compose deploy or restore from offsite backup).
# ==============================================================================

locals {
  common_tags = {
    project    = "war-alarm"
    managed_by = "terraform"
  }

  https_source_cidr = var.https_allowed_cidr != null ? var.https_allowed_cidr : var.admin_ssh_cidr

  # Every port that this template opens to inbound traffic.
  allowed_ingress_ports = var.enable_https_ingress ? [22, 443] : [22]

  # Ports that must never be reachable from the internet (Section 8.2).
  forbidden_ingress_ports = [5432, 5433, 8000]

  cloud_init = <<-EOT
    #cloud-config
    package_update: true
    packages:
      - ca-certificates
      - curl
      - docker.io
      - docker-compose-v2
    runcmd:
      - systemctl enable --now docker
      - usermod -aG docker ubuntu
      %{ if var.enable_https_ingress ~}
      - iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
      - netfilter-persistent save
      %{ endif ~}
  EOT
}

# ------------------------------------------------------------------------------
# Lookups
# ------------------------------------------------------------------------------
data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

data "oci_core_images" "ubuntu" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = var.ubuntu_version
  shape                    = var.instance_shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

# ------------------------------------------------------------------------------
# Network
# ------------------------------------------------------------------------------
resource "oci_core_vcn" "main" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = [var.vcn_cidr]
  display_name   = "${var.name_prefix}-vcn"
  dns_label      = "waralarm"
  freeform_tags  = local.common_tags
}

resource "oci_core_internet_gateway" "main" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "${var.name_prefix}-igw"
  enabled        = true
  freeform_tags  = local.common_tags
}

resource "oci_core_route_table" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "${var.name_prefix}-public-rt"
  freeform_tags  = local.common_tags

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.main.id
  }
}

resource "oci_core_security_list" "vm" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "${var.name_prefix}-vm-seclist"
  freeform_tags  = local.common_tags

  # Outbound: collectors, heartbeat, notification APIs, offsite SFTP backups.
  egress_security_rules {
    protocol         = "all"
    destination      = "0.0.0.0/0"
    destination_type = "CIDR_BLOCK"
    stateless        = false
  }

  # Inbound SSH strictly from the administrator CIDR.
  ingress_security_rules {
    protocol    = "6" # TCP
    source      = var.admin_ssh_cidr
    source_type = "CIDR_BLOCK"
    stateless   = false
    description = "SSH from administrator CIDR only"

    tcp_options {
      min = 22
      max = 22
    }
  }

  # Optional inbound HTTPS for a host reverse proxy (TLS termination).
  # for_each uses a non-sensitive key; the (sensitive) CIDR is referenced inside.
  dynamic "ingress_security_rules" {
    for_each = var.enable_https_ingress ? toset(["https"]) : toset([])
    content {
      protocol    = "6" # TCP
      source      = local.https_source_cidr
      source_type = "CIDR_BLOCK"
      stateless   = false
      description = "HTTPS reverse proxy (optional)"

      tcp_options {
        min = 443
        max = 443
      }
    }
  }

  lifecycle {
    precondition {
      condition     = length(setintersection(toset(local.allowed_ingress_ports), toset(local.forbidden_ingress_ports))) == 0
      error_message = "PostgreSQL (5432/5433) and API (8000) ports must never be opened to inbound internet traffic (PROJECT_GUIDELINE.md 8.2)."
    }
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.main.id
  cidr_block                 = var.subnet_cidr
  display_name               = "${var.name_prefix}-public-subnet"
  dns_label                  = "public"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.vm.id]
  prohibit_public_ip_on_vnic = false
  freeform_tags              = local.common_tags
}

# ------------------------------------------------------------------------------
# Compute: single Ubuntu VM (1 OCPU / 6 GB RAM baseline)
# ------------------------------------------------------------------------------
resource "oci_core_instance" "app" {
  compartment_id      = var.compartment_ocid
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[var.availability_domain_index].name
  display_name        = "${var.name_prefix}-vm"
  shape               = var.instance_shape
  freeform_tags       = local.common_tags

  shape_config {
    ocpus         = var.instance_ocpus
    memory_in_gbs = var.instance_memory_gbs
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu.images[0].id
    boot_volume_size_in_gbs = var.boot_volume_size_gbs
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = true
    display_name     = "${var.name_prefix}-vnic"
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_key
    user_data           = base64encode(local.cloud_init)
  }

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  lifecycle {
    # Prevent silent VM replacement (and loss of the local PostgreSQL volume)
    # when a newer Ubuntu image is published.
    ignore_changes = [source_details[0].source_id, metadata["user_data"]]
  }
}
