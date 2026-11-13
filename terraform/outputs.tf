output "vpc_id" {
  description = "NCP VPC ID"
  value       = ncloud_vpc.main.vpc_no
}

output "public_subnet_id" {
  description = "Public subnet ID (10.30.1.0/24)"
  value       = ncloud_subnet.public.id
}

output "private_subnet_id" {
  description = "Private subnet ID (10.30.2.0/24)"
  value       = ncloud_subnet.private.id
}

output "lb_mon_public_ip" {
  description = "Single public IP attached to vm-lb-mon"
  value       = ncloud_public_ip.lb_mon.public_ip
}

output "lb_mon_instance_no" {
  description = "Server instance number of vm-lb-mon"
  value       = ncloud_server.lb_mon.instance_no
}

output "lb_mon_incoming_volume_no" {
  description = "10 GB CB1 block storage ID mounted at /var/backups/waralarm_jail/incoming"
  value       = ncloud_block_storage.lb_mon_incoming.block_storage_no
}

output "web01_instance_no" {
  description = "Server instance number of vm-web01"
  value       = ncloud_server.web01.instance_no
}

output "web02_data_instance_no" {
  description = "Server instance number of vm-web02-data"
  value       = ncloud_server.web02_data.instance_no
}

output "total_cb1_storage_gb" {
  description = "Total CB1 block storage budget in GB (30 + 10 + 20 + 40 = 100 GB)"
  value       = local.total_cb1_gb
}

output "login_key_name" {
  description = "Pre-existing NCP login key name attached to all VMs (private key managed out-of-band, never stored in tfstate)"
  value       = data.ncloud_login_key.main.login_key_list[0].key_name
}
