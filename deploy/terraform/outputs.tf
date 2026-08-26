output "instance_id" {
  description = "EC2 instance ID."
  value       = aws_instance.app.id
}

output "public_ip" {
  description = "Elastic IP address of the instance. Point DNS here."
  value       = aws_eip.app.public_ip
}

output "dns_setup" {
  description = "What to do with the public IP: create an A record for your domain pointing at it (or use the IP directly for testing, though Caddy's automatic HTTPS needs a real domain to obtain a certificate)."
  value       = var.domain_name != "" ? "Create an A record: ${var.domain_name} -> ${aws_eip.app.public_ip}" : "Set var.domain_name and create an A record pointing it at ${aws_eip.app.public_ip}; Caddy needs a real domain to obtain a TLS certificate."
}

output "ssm_connect_command" {
  description = "Connect without SSH, via AWS Systems Manager Session Manager."
  value       = "aws ssm start-session --target ${aws_instance.app.id} --region ${var.aws_region}"
}

output "ssh_command" {
  description = "Connect via SSH (only works if var.key_name was set and var.ssh_cidr includes your current IP)."
  value       = var.key_name != "" ? "ssh ec2-user@${aws_eip.app.public_ip}" : "No key_name was set; use ssm_connect_command instead."
}

output "budget_name" {
  description = "Name of the AWS Budgets alarm created for this stack."
  value       = aws_budgets_budget.monthly.name
}
