variable "aws_region" {
  description = "AWS region to deploy into. The cost table in docs/aws.md is priced for us-east-1; other regions may differ."
  type        = string
  default     = "us-east-1"
}

variable "name_prefix" {
  description = "Short name used as a prefix for every resource name and tag (e.g. \"continuum\")."
  type        = string
  default     = "continuum"
}

variable "instance_type" {
  description = "EC2 instance type. t4g.small (ARM64 Graviton, 2 vCPU, 2 GiB) is the sizing this stack was costed for; t4g.micro (1 GiB) is too tight for agent sandboxes plus the control plane and Caddy."
  type        = string
  default     = "t4g.small"
}

variable "root_volume_size_gb" {
  description = "Root EBS volume size in GiB (gp3)."
  type        = number
  default     = 30
}

variable "ssh_cidr" {
  description = "CIDR block allowed to reach port 22 (SSH), e.g. \"203.0.113.4/32\" for your current public IP. There is no default on purpose — you must set this. If you don't have a static IP, leave SSH unused entirely and connect via SSM Session Manager instead (see outputs.ssm_connect_command)."
  type        = string

  validation {
    condition     = var.ssh_cidr != "0.0.0.0/0"
    error_message = "ssh_cidr must not be 0.0.0.0/0. Restrict it to your own IP/CIDR, or rely on SSM Session Manager and never open port 22 to the world."
  }
}

variable "key_name" {
  description = "Name of an existing EC2 key pair to associate with the instance, for SSH access. Leave empty to skip SSH entirely and rely on SSM Session Manager (the IAM instance profile grants it either way)."
  type        = string
  default     = ""
}

variable "repo_url" {
  description = "Git URL Terraform clones on first boot to get deploy/Dockerfile, deploy/docker-compose.yml, deploy/Caddyfile and deploy/.env.example onto the instance."
  type        = string
  default     = "https://github.com/iamknownstranger/continue.git"
}

variable "git_ref" {
  description = "Branch, tag, or commit of repo_url to check out before running docker compose up."
  type        = string
  default     = "main"
}

variable "domain_name" {
  description = "Domain name you will point at the instance's Elastic IP (e.g. \"continuum.example.com\"). Used to populate CONTINUUM_DOMAIN in the instance's .env for Caddy's automatic HTTPS. Leave empty to configure it manually after apply."
  type        = string
  default     = ""
}

variable "caddy_acme_email" {
  description = "Email address Caddy registers with Let's Encrypt for TLS certificate issuance and expiry notices. Leave empty to skip (Caddy will still work but you won't get renewal-failure emails)."
  type        = string
  default     = ""
}

variable "anthropic_api_key" {
  description = "Anthropic API key, written into the instance's deploy/.env as ANTHROPIC_API_KEY. Billed by Anthropic separately from AWS — not covered by AWS credits."
  type        = string
  sensitive   = true
  default     = ""
}

variable "openai_api_key" {
  description = "OpenAI (or OpenAI-compatible endpoint) API key, written into the instance's deploy/.env as OPENAI_API_KEY. Only needed if agentenv.yaml binds a role to the openai_compatible backend."
  type        = string
  sensitive   = true
  default     = ""
}

variable "continuum_auth_token" {
  description = "Bearer token the control plane requires on /v1/* and the attach WebSocket. Generate with: openssl rand -hex 32"
  type        = string
  sensitive   = true
}

variable "continuum_relay_token" {
  description = "Shared secret for `continuum relay serve`/`relay connect` (CONTINUUM_RELAY_TOKEN), written into the instance's deploy/.env. Only relevant if this instance is running the relay topology. Leave empty and the relay (if started) will warn that it accepts any host."
  type        = string
  sensitive   = true
  default     = ""
}

variable "budget_limit_usd" {
  description = "Monthly cost limit (USD) for the AWS Budgets alarm. Alerts fire at 50% and 80% of this limit. Set it comfortably under your remaining credits, e.g. 20."
  type        = number
  default     = 20
}

variable "budget_alert_email" {
  description = "Email address that receives the AWS Budgets 50%/80% threshold alerts. Required — this is the guardrail that catches a runaway bill before it eats your credits."
  type        = string
}

variable "extra_tags" {
  description = "Extra tags merged onto every resource this stack creates."
  type        = map(string)
  default     = {}
}
