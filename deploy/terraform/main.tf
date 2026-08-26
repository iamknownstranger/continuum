provider "aws" {
  region = var.aws_region
}

locals {
  tags = merge(
    {
      Project   = var.name_prefix
      ManagedBy = "terraform"
    },
    var.extra_tags
  )

  subnet_id = data.aws_subnets.default.ids[0]
}

# ---------------------------------------------------------------------------
# Default VPC — deliberately not a custom VPC. A NAT Gateway (~$32/mo) would
# eat a third of the $100 credit budget by itself; the default VPC's subnets
# already auto-assign public IPs, which is all a single public instance needs.
# ---------------------------------------------------------------------------

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

# ---------------------------------------------------------------------------
# AMI — Amazon Linux 2023, arm64, looked up at apply time. Never hardcode an
# AMI id: they are region-specific and rotate as AL2023 ships new builds.
# ---------------------------------------------------------------------------

data "aws_ami" "al2023_arm64" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-*-kernel-*-arm64"]
  }

  filter {
    name   = "architecture"
    values = ["arm64"]
  }

  filter {
    name   = "root-device-type"
    values = ["ebs"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# ---------------------------------------------------------------------------
# Security group — 22 restricted to an operator-supplied CIDR (never
# 0.0.0.0/0, enforced by a variable validation block), 80/443 open for Caddy.
# ---------------------------------------------------------------------------

resource "aws_security_group" "app" {
  name        = "${var.name_prefix}-app-sg"
  description = "Continuum app instance: restricted SSH, public HTTP/HTTPS"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "SSH from an operator-controlled CIDR"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.ssh_cidr]
  }

  ingress {
    description = "HTTP (Caddy redirects to HTTPS)"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "All outbound"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(local.tags, { Name = "${var.name_prefix}-app-sg" })
}

# ---------------------------------------------------------------------------
# IAM — instance profile with SSM Session Manager access, so SSH is optional.
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ec2_ssm" {
  name               = "${var.name_prefix}-ec2-ssm-role"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json
  tags               = local.tags
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.ec2_ssm.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "ec2_ssm" {
  name = "${var.name_prefix}-ec2-ssm-profile"
  role = aws_iam_role.ec2_ssm.name
}

# ---------------------------------------------------------------------------
# The instance itself.
# ---------------------------------------------------------------------------

resource "aws_instance" "app" {
  ami                         = data.aws_ami.al2023_arm64.id
  instance_type               = var.instance_type
  subnet_id                   = local.subnet_id
  vpc_security_group_ids      = [aws_security_group.app.id]
  iam_instance_profile        = aws_iam_instance_profile.ec2_ssm.name
  key_name                    = var.key_name != "" ? var.key_name : null
  associate_public_ip_address = true

  # T4g instances default to "unlimited" burst-credit mode, which can bill
  # extra if sustained CPU usage exceeds baseline. Pin it to "standard" so
  # a busy agent workload throttles instead of surprising the credit budget.
  credit_specification {
    cpu_credits = "standard"
  }

  root_block_device {
    volume_size           = var.root_volume_size_gb
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  user_data = templatefile("${path.module}/templates/user_data.sh.tftpl", {
    repo_url              = var.repo_url
    git_ref               = var.git_ref
    domain_name           = var.domain_name
    caddy_acme_email      = var.caddy_acme_email
    anthropic_api_key     = var.anthropic_api_key
    openai_api_key        = var.openai_api_key
    continuum_relay_token = var.continuum_relay_token
    continuum_auth_token  = var.continuum_auth_token
  })
  user_data_replace_on_change = true

  tags = merge(local.tags, { Name = "${var.name_prefix}-app" })

  # The AMI data source tracks "most recent" on every plan. Without this, a
  # new AL2023 build would force-replace the instance (and its root volume,
  # and anything docker has running) on a totally unrelated `terraform
  # apply`. Refresh deliberately: `terraform taint aws_instance.app`.
  lifecycle {
    ignore_changes = [ami]
  }
}

# ---------------------------------------------------------------------------
# Elastic IP. As of AWS's Feb 2024 pricing change this bills ~$0.005/hr
# (~$3.65/mo) regardless of attachment state — see docs/aws.md for the full
# breakdown. It no longer has a "free while attached" tier; the only way to
# stop paying for it is to release it (`terraform destroy`).
# ---------------------------------------------------------------------------

resource "aws_eip" "app" {
  domain     = "vpc"
  instance   = aws_instance.app.id
  tags       = merge(local.tags, { Name = "${var.name_prefix}-eip" })
  depends_on = [aws_instance.app]
}

# ---------------------------------------------------------------------------
# AWS Budgets — the guardrail that matters most with $100 of credits.
# Alerts at 50% and 80% of budget_limit_usd, both to budget_alert_email.
# ---------------------------------------------------------------------------

resource "aws_budgets_budget" "monthly" {
  name         = "${var.name_prefix}-monthly-budget"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }
}
