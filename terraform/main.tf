locals {
  total_cb1_gb   = var.lb_mon_root_gb + var.lb_mon_backup_gb + var.web01_root_gb + var.web02_data_root_gb
  lb_mon_cidr    = "${var.lb_mon_private_ip}/32"
  web01_cidr     = "${var.web01_private_ip}/32"
  web02_cidr     = "${var.web02_data_private_ip}/32"
  dns_primary    = "169.254.169.53/32"
  dns_secondary  = "169.254.169.54/32"
  imds_cidr      = "169.254.169.254/32"
  repo_ip_tuples = [for idx, ip in var.ncp_repo_ips : { idx = idx, cidr = ip }]
}

# ------------------------------------------------------------------------------
# 1. VPC, Subnets & Route Tables
# ------------------------------------------------------------------------------
resource "ncloud_vpc" "main" {
  name            = "${var.project_name}-vpc"
  ipv4_cidr_block = var.vpc_cidr

  lifecycle {
    precondition {
      condition     = local.total_cb1_gb <= 100
      error_message = "Total CB1 storage budget across all 3 VMs and backup volume must not exceed 100 GB."
    }
  }
}

resource "ncloud_network_acl" "public" {
  vpc_no      = ncloud_vpc.main.vpc_no
  name        = "${var.project_name}-nacl-public"
  description = "Stateless NACL for public subnet (vm-lb-mon only)"
}

resource "ncloud_network_acl" "private" {
  vpc_no      = ncloud_vpc.main.vpc_no
  name        = "${var.project_name}-nacl-private"
  description = "Stateless NACL for isolated private subnet (vm-web01 and vm-web02-data)"
}

resource "ncloud_subnet" "public" {
  vpc_no         = ncloud_vpc.main.vpc_no
  subnet         = var.public_subnet_cidr
  zone           = var.zone
  network_acl_no = ncloud_network_acl.public.id
  subnet_type    = "PUBLIC"
  usage_type     = "GEN"
  name           = "${var.project_name}-subnet-public"
}

resource "ncloud_subnet" "private" {
  vpc_no         = ncloud_vpc.main.vpc_no
  subnet         = var.private_subnet_cidr
  zone           = var.zone
  network_acl_no = ncloud_network_acl.private.id
  subnet_type    = "PRIVATE"
  usage_type     = "GEN"
  name           = "${var.project_name}-subnet-private"
}

resource "ncloud_route_table" "public" {
  vpc_no                = ncloud_vpc.main.vpc_no
  supported_subnet_type = "PUBLIC"
  name                  = "${var.project_name}-rt-public"
  description           = "Public route table with default NCP IGW route"
}

resource "ncloud_route_table" "private" {
  vpc_no                = ncloud_vpc.main.vpc_no
  supported_subnet_type = "PRIVATE"
  name                  = "${var.project_name}-rt-private"
  description           = "Private route table with LOCAL-only routing (no IGW, no NATGW)"
}

resource "ncloud_route_table_association" "public" {
  route_table_no = ncloud_route_table.public.id
  subnet_no      = ncloud_subnet.public.id
}

resource "ncloud_route_table_association" "private" {
  #checkov:skip=CKV_NCP_22:False positive on private route table association — ncloud_route_table.private intentionally omits IGW/NAT routes to block direct Internet egress from private VMs
  route_table_no = ncloud_route_table.private.id
  subnet_no      = ncloud_subnet.private.id
}

# ------------------------------------------------------------------------------
# 2. Stateless Network ACL Rules (1 ncloud_network_acl_rule resource per NACL)
# Public NACL: 30/40 rules (13 inbound, 17 outbound)
# Private NACL: 31/40 rules (16 inbound, 15 outbound)
# Priorities 197-199 enforce explicit protocol-level DROP catch-all rules.
# ------------------------------------------------------------------------------
resource "ncloud_network_acl_rule" "public" {
  network_acl_no = ncloud_network_acl.public.id

  # --- Inbound (13 rules) ---
  inbound {
    priority    = 10
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.admin_ssh_cidr
    port_range  = "22"
    description = "Admin bastion SSH inbound"
  }
  inbound {
    priority    = 20
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "80"
    description = "HTTP inbound (Nginx 301 redirect to HTTPS)"
  }
  inbound {
    priority    = 30
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "443"
    description = "HTTPS TLS inbound to Nginx LB"
  }
  inbound {
    priority    = 40
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "22"
    description = "web02-data SFTP backup/restore inbound to lb-mon chroot"
  }
  inbound {
    priority    = 50
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "8888"
    description = "web01 tinyproxy egress proxy request"
  }
  inbound {
    priority    = 60
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "8888"
    description = "web02-data tinyproxy egress proxy request"
  }
  inbound {
    priority    = 70
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "32768-65535"
    description = "web01 ephemeral TCP return traffic to lb-mon"
  }
  inbound {
    priority    = 80
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "32768-65535"
    description = "web02-data ephemeral TCP return traffic to lb-mon"
  }
  inbound {
    priority    = 90
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "32768-65535"
    description = "Linux ephemeral TCP return traffic for tinyproxy/IMDS/repo outbound clients"
  }
  inbound {
    priority    = 100
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "32768-65535"
    description = "Linux ephemeral UDP return traffic for DNS and NTP clients"
  }
  inbound {
    priority    = 197
    protocol    = "TCP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP TCP inbound"
  }
  inbound {
    priority    = 198
    protocol    = "UDP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP UDP inbound"
  }
  inbound {
    priority    = 199
    protocol    = "ICMP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    description = "Explicit default DROP ICMP inbound"
  }

  # --- Outbound (17 rules) ---
  outbound {
    priority    = 10
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.admin_ssh_cidr
    port_range  = "1024-65535"
    description = "SSH return traffic to admin CIDR"
  }
  outbound {
    priority    = 20
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "1024-65535"
    description = "HTTP/HTTPS return traffic to external clients"
  }
  # Note: vm-lb-mon hosts tinyproxy, which originates outbound HTTP/HTTPS to L7 allowlisted
  # CDN-backed OSINT feeds/webhooks with dynamic IPs; non-proxy lb-mon containers and apt
  # are restricted at the host via DOCKER-USER bridge isolation and 99waralarm-proxy.
  outbound {
    priority    = 30
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "80"
    description = "Outbound HTTP for tinyproxy allowlisted hosts and proxy-routed updates"
  }
  outbound {
    priority    = 40
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "443"
    description = "Outbound HTTPS for tinyproxy allowlisted OSINT feeds/webhooks"
  }
  outbound {
    priority    = 50
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = "0.0.0.0/0"
    port_range  = "123"
    description = "NTP time synchronization outbound"
  }
  outbound {
    priority    = 60
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_primary
    port_range  = "53"
    description = "NCP VPC internal DNS primary"
  }
  outbound {
    priority    = 70
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_secondary
    port_range  = "53"
    description = "NCP VPC internal DNS secondary"
  }
  outbound {
    priority    = 80
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.imds_cidr
    port_range  = "80"
    description = "NCP instance metadata service"
  }
  dynamic "outbound" {
    for_each = { for item in local.repo_ip_tuples : item.idx => item.cidr }
    content {
      priority    = 90 + outbound.key
      protocol    = "TCP"
      rule_action = "ALLOW"
      ip_block    = outbound.value
      port_range  = "80"
      description = "NCP internal repo.ncloud.com mirror"
    }
  }
  outbound {
    priority    = 100
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.private_subnet_cidr
    port_range  = "22"
    description = "Bastion SSH outbound to private subnet hosts"
  }
  outbound {
    priority    = 110
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.private_subnet_cidr
    port_range  = "8000"
    description = "Nginx LB and Prometheus scrape to private API instances"
  }
  outbound {
    priority    = 120
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.private_subnet_cidr
    port_range  = "9100"
    description = "Prometheus scrape to private node_exporter instances"
  }
  outbound {
    priority    = 130
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = var.private_subnet_cidr
    port_range  = "32768-65535"
    description = "Ephemeral TCP responses from lb-mon to private subnet requests"
  }
  outbound {
    priority    = 197
    protocol    = "TCP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP TCP outbound"
  }
  outbound {
    priority    = 198
    protocol    = "UDP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP UDP outbound"
  }
  outbound {
    priority    = 199
    protocol    = "ICMP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    description = "Explicit default DROP ICMP outbound"
  }
}

resource "ncloud_network_acl_rule" "private" {
  network_acl_no = ncloud_network_acl.private.id

  # --- Inbound (16 rules) ---
  inbound {
    priority    = 10
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "22"
    description = "SSH inbound from lb-mon bastion"
  }
  inbound {
    priority    = 20
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "8000"
    description = "FastAPI HTTP and /metrics scrape from lb-mon"
  }
  inbound {
    priority    = 30
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "9100"
    description = "Prometheus node_exporter scrape from lb-mon"
  }
  inbound {
    priority    = 40
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "32768-65535"
    description = "Return traffic from lb-mon tinyproxy and SFTP"
  }
  inbound {
    priority    = 50
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "5432"
    description = "PostgreSQL 16 inbound from web01"
  }
  inbound {
    priority    = 60
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "6379"
    description = "Redis 7 inbound from web02-data"
  }
  inbound {
    priority    = 70
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "32768-65535"
    description = "PostgreSQL return traffic from web02-data to web01"
  }
  inbound {
    priority    = 80
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "32768-65535"
    description = "Redis return traffic from web01 to web02-data"
  }
  inbound {
    priority    = 90
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_primary
    port_range  = "32768-65535"
    description = "NCP VPC primary DNS response"
  }
  inbound {
    priority    = 100
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_secondary
    port_range  = "32768-65535"
    description = "NCP VPC secondary DNS response"
  }
  inbound {
    priority    = 110
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.imds_cidr
    port_range  = "32768-65535"
    description = "NCP IMDS response"
  }
  dynamic "inbound" {
    for_each = { for item in local.repo_ip_tuples : item.idx => item.cidr }
    content {
      priority    = 120 + inbound.key
      protocol    = "TCP"
      rule_action = "ALLOW"
      ip_block    = inbound.value
      port_range  = "32768-65535"
      description = "NCP internal repo.ncloud.com response"
    }
  }
  inbound {
    priority    = 197
    protocol    = "TCP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP TCP inbound"
  }
  inbound {
    priority    = 198
    protocol    = "UDP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP UDP inbound"
  }
  inbound {
    priority    = 199
    protocol    = "ICMP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    description = "Explicit default DROP ICMP inbound"
  }

  # --- Outbound (15 rules) ---
  outbound {
    priority    = 10
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "22"
    description = "SFTP backup/restore outbound to lb-mon"
  }
  outbound {
    priority    = 20
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "8888"
    description = "HTTP/HTTPS egress proxy traffic to lb-mon tinyproxy"
  }
  outbound {
    priority    = 30
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.lb_mon_cidr
    port_range  = "32768-65535"
    description = "Return traffic to lb-mon SSH/API/node_exporter requests"
  }
  outbound {
    priority    = 40
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "5432"
    description = "PostgreSQL 16 outbound from web01 to web02-data"
  }
  outbound {
    priority    = 50
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "6379"
    description = "Redis 7 outbound from web02-data to web01"
  }
  outbound {
    priority    = 60
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web01_cidr
    port_range  = "32768-65535"
    description = "PostgreSQL return traffic from web02-data to web01"
  }
  outbound {
    priority    = 70
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.web02_cidr
    port_range  = "32768-65535"
    description = "Redis return traffic from web01 to web02-data"
  }
  outbound {
    priority    = 80
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_primary
    port_range  = "53"
    description = "NCP VPC primary DNS outbound"
  }
  outbound {
    priority    = 90
    protocol    = "UDP"
    rule_action = "ALLOW"
    ip_block    = local.dns_secondary
    port_range  = "53"
    description = "NCP VPC secondary DNS outbound"
  }
  outbound {
    priority    = 100
    protocol    = "TCP"
    rule_action = "ALLOW"
    ip_block    = local.imds_cidr
    port_range  = "80"
    description = "NCP IMDS outbound"
  }
  dynamic "outbound" {
    for_each = { for item in local.repo_ip_tuples : item.idx => item.cidr }
    content {
      priority    = 110 + outbound.key
      protocol    = "TCP"
      rule_action = "ALLOW"
      ip_block    = outbound.value
      port_range  = "80"
      description = "NCP internal repo.ncloud.com direct access"
    }
  }
  outbound {
    priority    = 197
    protocol    = "TCP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP TCP outbound"
  }
  outbound {
    priority    = 198
    protocol    = "UDP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    port_range  = "1-65535"
    description = "Explicit default DROP UDP outbound"
  }
  outbound {
    priority    = 199
    protocol    = "ICMP"
    rule_action = "DROP"
    ip_block    = "0.0.0.0/0"
    description = "Explicit default DROP ICMP outbound"
  }
}

# ------------------------------------------------------------------------------
# 3. Stateful Access Control Groups (explicit Inbound & Outbound)
# ------------------------------------------------------------------------------
resource "ncloud_access_control_group" "lb_mon" {
  vpc_no      = ncloud_vpc.main.vpc_no
  name        = "acg-lb-mon"
  description = "Stateful ACG for vm-lb-mon (Nginx, tinyproxy, monitoring, SFTP jail)"
}

resource "ncloud_access_control_group" "web01" {
  vpc_no      = ncloud_vpc.main.vpc_no
  name        = "acg-web01"
  description = "Stateful ACG for vm-web01 (FastAPI api #1 and Redis 7)"
}

resource "ncloud_access_control_group" "web02_data" {
  vpc_no      = ncloud_vpc.main.vpc_no
  name        = "acg-web02-data"
  description = "Stateful ACG for vm-web02-data (PostgreSQL 16, FastAPI api #2, worker, orchestrator)"
}

resource "ncloud_access_control_group_rule" "lb_mon" {
  #checkov:skip=CKV_NCP_25:Stateful ACG on edge LB allows inbound 80/443 strictly for TLS redirect and HTTPS ingress to Nginx (L7 reverse proxy); SSH 22 is locked to admin_ssh_cidr
  #checkov:skip=CKV_NCP_3:Outbound 80/443 to 0.0.0.0/0 is required strictly so vm-lb-mon's tinyproxy allowlist container can resolve/reach dynamic CDN IPs for upstream OS feeds and alert webhooks; lb_mon_internal Docker network and host apt traffic cannot bypass tinyproxy
  access_control_group_no = ncloud_access_control_group.lb_mon.id

  inbound {
    protocol    = "TCP"
    ip_block    = var.admin_ssh_cidr
    port_range  = "22"
    description = "Admin SSH access"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = "0.0.0.0/0"
    port_range  = "80"
    description = "HTTP redirect ingress"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = "0.0.0.0/0"
    port_range  = "443"
    description = "HTTPS TLS ingress"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "22"
    description = "SFTP backup/restore strictly from web02-data"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "8888"
    description = "tinyproxy requests from web01"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "8888"
    description = "tinyproxy requests from web02-data"
  }

  # vm-lb-mon hosts tinyproxy, so ACG permits outbound TCP 80/443 for L7 allowlisted
  # dynamic CDN destinations; non-proxy containers & apt are blocked from direct egress on-host.
  outbound {
    protocol    = "TCP"
    ip_block    = "0.0.0.0/0"
    port_range  = "80"
    description = "HTTP outbound via tinyproxy / proxy-routed updates"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = "0.0.0.0/0"
    port_range  = "443"
    description = "HTTPS outbound via tinyproxy / OSINT feeds / webhooks"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = "0.0.0.0/0"
    port_range  = "123"
    description = "NTP outbound"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_primary
    port_range  = "53"
    description = "NCP VPC primary DNS"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_secondary
    port_range  = "53"
    description = "NCP VPC secondary DNS"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.imds_cidr
    port_range  = "80"
    description = "NCP IMDS"
  }
  dynamic "outbound" {
    for_each = toset(var.ncp_repo_ips)
    content {
      protocol    = "TCP"
      ip_block    = outbound.value
      port_range  = "80"
      description = "NCP repo.ncloud.com direct mirror"
    }
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "22"
    description = "Bastion SSH to web01"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "22"
    description = "Bastion SSH to web02-data"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "8000"
    description = "Nginx LB & Prometheus scrape to web01 API"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "8000"
    description = "Nginx LB & Prometheus scrape to web02-data API"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "9100"
    description = "Prometheus scrape to web01 node_exporter"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "9100"
    description = "Prometheus scrape to web02-data node_exporter"
  }
}

resource "ncloud_access_control_group_rule" "web01" {
  access_control_group_no = ncloud_access_control_group.web01.id

  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "22"
    description = "SSH from lb-mon bastion"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "8000"
    description = "FastAPI #1 HTTP and /metrics from lb-mon"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "9100"
    description = "node_exporter scrape from lb-mon"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "6379"
    description = "Redis 7 cache access from web02-data API #2"
  }

  outbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "8888"
    description = "HTTP/HTTPS egress strictly via lb-mon tinyproxy"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web02_cidr
    port_range  = "5432"
    description = "PostgreSQL 16 queries to web02-data"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_primary
    port_range  = "53"
    description = "NCP VPC primary DNS"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_secondary
    port_range  = "53"
    description = "NCP VPC secondary DNS"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.imds_cidr
    port_range  = "80"
    description = "NCP IMDS"
  }
  dynamic "outbound" {
    for_each = toset(var.ncp_repo_ips)
    content {
      protocol    = "TCP"
      ip_block    = outbound.value
      port_range  = "80"
      description = "NCP repo.ncloud.com direct mirror"
    }
  }
}

resource "ncloud_access_control_group_rule" "web02_data" {
  access_control_group_no = ncloud_access_control_group.web02_data.id

  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "22"
    description = "SSH from lb-mon bastion"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "8000"
    description = "FastAPI #2 HTTP and /metrics from lb-mon"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "9100"
    description = "node_exporter scrape from lb-mon"
  }
  inbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "5432"
    description = "PostgreSQL 16 access from web01 API #1"
  }

  outbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "22"
    description = "SFTP backup upload and /restore fetch to lb-mon"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.lb_mon_cidr
    port_range  = "8888"
    description = "HTTP/HTTPS egress strictly via lb-mon tinyproxy"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.web01_cidr
    port_range  = "6379"
    description = "Redis 7 cache access on web01"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_primary
    port_range  = "53"
    description = "NCP VPC primary DNS"
  }
  outbound {
    protocol    = "UDP"
    ip_block    = local.dns_secondary
    port_range  = "53"
    description = "NCP VPC secondary DNS"
  }
  outbound {
    protocol    = "TCP"
    ip_block    = local.imds_cidr
    port_range  = "80"
    description = "NCP IMDS"
  }
  dynamic "outbound" {
    for_each = toset(var.ncp_repo_ips)
    content {
      protocol    = "TCP"
      ip_block    = outbound.value
      port_range  = "80"
      description = "NCP repo.ncloud.com direct mirror"
    }
  }
}

# ------------------------------------------------------------------------------
# 4. KVM Images, Server Specs, Pre-created Login Key, NICs, VMs, Block Storage & Single Public IP
# ------------------------------------------------------------------------------
# Pre-create the SSH login key out-of-band in NCP Console/CLI so private_key never enters tfstate.
data "ncloud_login_key" "main" {
  filter {
    name   = "key_name"
    values = [var.login_key_name]
  }
}

data "ncloud_server_image_numbers" "ubuntu_kvm" {
  server_image_name = var.kvm_server_image_name

  filter {
    name   = "hypervisor_type"
    values = ["KVM"]
  }
}

data "ncloud_server_specs" "lb_mon" {
  filter {
    name   = "server_spec_code"
    values = [var.lb_mon_server_spec]
  }
  filter {
    name   = "hypervisor_type"
    values = ["KVM"]
  }
}

data "ncloud_server_specs" "web01" {
  filter {
    name   = "server_spec_code"
    values = [var.web01_server_spec]
  }
  filter {
    name   = "hypervisor_type"
    values = ["KVM"]
  }
}

data "ncloud_server_specs" "web02_data" {
  filter {
    name   = "server_spec_code"
    values = [var.web02_data_server_spec]
  }
  filter {
    name   = "hypervisor_type"
    values = ["KVM"]
  }
}

resource "ncloud_network_interface" "lb_mon" {
  name                  = "${var.project_name}-nic-lb-mon"
  subnet_no             = ncloud_subnet.public.id
  private_ip            = var.lb_mon_private_ip
  access_control_groups = [ncloud_access_control_group.lb_mon.id]
  description           = "Fixed primary NIC for vm-lb-mon"
}

resource "ncloud_network_interface" "web01" {
  name                  = "${var.project_name}-nic-web01"
  subnet_no             = ncloud_subnet.private.id
  private_ip            = var.web01_private_ip
  access_control_groups = [ncloud_access_control_group.web01.id]
  description           = "Fixed primary NIC for vm-web01"
}

resource "ncloud_network_interface" "web02_data" {
  name                  = "${var.project_name}-nic-web02-data"
  subnet_no             = ncloud_subnet.private.id
  private_ip            = var.web02_data_private_ip
  access_control_groups = [ncloud_access_control_group.web02_data.id]
  description           = "Fixed primary NIC for vm-web02-data"
}

resource "ncloud_server" "lb_mon" {
  #checkov:skip=CKV_NCP_6:NCP createServerInstances only supports is_encrypted_base_block_storage_volume for RHV server images; Stage 3 uses KVM (g3/CB1) instances where setting that RHV-only flag fails provisioning
  name                           = "vm-lb-mon"
  subnet_no                      = ncloud_subnet.public.id
  zone                           = var.zone
  server_image_number            = data.ncloud_server_image_numbers.ubuntu_kvm.image_number_list[0].server_image_number
  server_spec_code               = data.ncloud_server_specs.lb_mon.server_spec_list[0].server_spec_code
  login_key_name                 = data.ncloud_login_key.main.login_key_list[0].key_name
  base_block_storage_size        = var.lb_mon_root_gb
  base_block_storage_volume_type = "CB1"
  description                    = "Edge Nginx LB, tinyproxy, Prometheus/Alertmanager/Grafana, SFTP chroot host"

  network_interface {
    network_interface_no = ncloud_network_interface.lb_mon.id
    order                = 0
  }
}

resource "ncloud_block_storage" "lb_mon_incoming" {
  server_instance_no = ncloud_server.lb_mon.instance_no
  name               = "${var.project_name}-sftp-incoming"
  size               = var.lb_mon_backup_gb
  zone               = var.zone
  hypervisor_type    = "KVM"
  volume_type        = "CB1"
  description        = "Dedicated 10 GB CB1 volume for /var/backups/waralarm_jail/incoming"
}

resource "ncloud_public_ip" "lb_mon" {
  #checkov:skip=CKV_NCP_23:Single public IP is intentionally allocated strictly for the vm-lb-mon edge reverse proxy; vm-web01 and vm-web02-data remain private without public IPs
  server_instance_no = ncloud_server.lb_mon.instance_no
  description        = "Single public IP bound strictly to vm-lb-mon"
}

resource "ncloud_server" "web01" {
  #checkov:skip=CKV_NCP_6:NCP createServerInstances only supports is_encrypted_base_block_storage_volume for RHV server images; Stage 3 uses KVM (g3/CB1) instances where setting that RHV-only flag fails provisioning
  name                           = "vm-web01"
  subnet_no                      = ncloud_subnet.private.id
  zone                           = var.zone
  server_image_number            = data.ncloud_server_image_numbers.ubuntu_kvm.image_number_list[0].server_image_number
  server_spec_code               = data.ncloud_server_specs.web01.server_spec_list[0].server_spec_code
  login_key_name                 = data.ncloud_login_key.main.login_key_list[0].key_name
  base_block_storage_size        = var.web01_root_gb
  base_block_storage_volume_type = "CB1"
  description                    = "Private compute VM hosting FastAPI api #1, Redis 7, node_exporter"

  network_interface {
    network_interface_no = ncloud_network_interface.web01.id
    order                = 0
  }
}

resource "ncloud_server" "web02_data" {
  #checkov:skip=CKV_NCP_6:NCP createServerInstances only supports is_encrypted_base_block_storage_volume for RHV server images; Stage 3 uses KVM (g3/CB1) instances where setting that RHV-only flag fails provisioning
  name                           = "vm-web02-data"
  subnet_no                      = ncloud_subnet.private.id
  zone                           = var.zone
  server_image_number            = data.ncloud_server_image_numbers.ubuntu_kvm.image_number_list[0].server_image_number
  server_spec_code               = data.ncloud_server_specs.web02_data.server_spec_list[0].server_spec_code
  login_key_name                 = data.ncloud_login_key.main.login_key_list[0].key_name
  base_block_storage_size        = var.web02_data_root_gb
  base_block_storage_volume_type = "CB1"
  description                    = "Private data & worker VM hosting PG16, FastAPI api #2, worker, orchestrator, node_exporter"

  network_interface {
    network_interface_no = ncloud_network_interface.web02_data.id
    order                = 0
  }
}
