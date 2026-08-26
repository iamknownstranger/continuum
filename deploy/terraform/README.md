# Terraform: Continuum on AWS

Provisions one EC2 instance running the `deploy/` compose stack, plus a budget
alarm. See [`docs/aws.md`](../../docs/aws.md) for the runbook, the cost
breakdown, and what is and isn't secured.

```bash
cp terraform.tfvars.example terraform.tfvars   # fill it in
terraform init
terraform apply
```

## Choices worth knowing about

- **Default VPC, not a custom one.** A custom VPC wants a NAT Gateway at
  ~$32/mo, which would eat a third of a $100 budget before running anything.
- **AMI is looked up, never hardcoded.** AMI ids are region-specific and
  rotate. `lifecycle { ignore_changes = [ami] }` stops an unrelated `apply`
  from replacing your instance — and its disk — because Amazon shipped a new
  build. Refresh deliberately with `terraform taint aws_instance.app`.
- **`cpu_credits = "standard"`.** T-series defaults to `unlimited`, which bills
  extra under sustained load. Throttling is the right trade on a fixed budget.
- **SSM by default.** The instance profile allows Session Manager, so SSH is
  optional. `ssh_cidr` has no default and must never be `0.0.0.0/0`.
- **Secrets reach the box through `user_data`**, which means they are in the
  Terraform state file. Keep state private; use a remote backend with
  encryption for anything shared.
