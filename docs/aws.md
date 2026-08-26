# Running Continuum on AWS

A single small EC2 instance runs the control plane, the relay and a TLS front
end. This is sized for an account with **$100 of credits**, so the cost is
stated up front and the guardrails are part of the Terraform.

## What it costs

`us-east-1`, on-demand, one `t4g.small`. Prices are indicative — check the
[AWS calculator](https://calculator.aws) for your region before relying on
them.

| Line item | Rate | Monthly |
|---|---|---:|
| `t4g.small` (2 vCPU, 2 GiB, Graviton) | $0.0168/hr × 730 | **$12.26** |
| 30 GiB gp3 root volume | $0.08/GiB-mo | **$2.40** |
| Public IPv4 address (the Elastic IP) | $0.005/hr × 730 | **$3.65** |
| Data transfer out | first 100 GB/mo free | **$0.00** |
| AWS Budgets | first two budgets free | **$0.00** |
| | **Total** | **~$18.30/mo** |

**$100 of credits ≈ 5 months.**

Three things that will change that number:

- **Anthropic API usage is not AWS.** It is billed by Anthropic, against your
  own account, and your AWS credits do not touch it. This is by far the most
  likely way to spend more than you planned — an agent loop calling Opus can
  outspend the whole EC2 bill in an afternoon. Set limits on the Anthropic
  side too.
- **The Elastic IP bills whether or not it is attached.** Since AWS's February
  2024 IPv4 change there is no free tier for it. `terraform destroy` releases
  it; stopping the instance does not.
- **A stopped instance still pays for its EBS volume** ($2.40/mo here). Only
  `terraform destroy` takes you to zero.

The Terraform pins `cpu_credits = "standard"` on the instance. T-series
instances default to `unlimited`, which silently bills extra when sustained
CPU exceeds baseline — exactly what a busy agent does. Standard throttles
instead, which is the right trade when the budget is fixed.

## Before you start

- An AWS account with credentials configured (`aws configure` or `AWS_PROFILE`)
- Terraform ≥ 1.5
- A domain you control, whose DNS you can edit
- Optionally an Anthropic API key

## Deploy

```bash
cd deploy/terraform
cp terraform.tfvars.example terraform.tfvars
```

Fill in `terraform.tfvars`. Generate the two tokens with `openssl rand -hex 32`
— they are what stands between your agent and the public internet:

```hcl
domain_name           = "continuum.example.com"
caddy_acme_email      = "you@example.com"
continuum_auth_token  = "<openssl rand -hex 32>"
continuum_relay_token = "<openssl rand -hex 32>"
budget_alert_email    = "you@example.com"
budget_limit_usd      = 25
ssh_cidr              = "203.0.113.4/32"   # your IP, never 0.0.0.0/0
```

Then:

```bash
terraform init
terraform apply
```

Point your domain's **A record** at the `public_ip` output, and wait for DNS to
propagate **before** the stack tries to get a certificate. Let's Encrypt rate
limits failed challenges, so a premature start costs you an hour.

Verify:

```bash
curl https://continuum.example.com/health          # {"ok":true,...}
curl https://continuum.example.com/v1/sessions     # 401 -- auth is on
curl -H "Authorization: Bearer $TOKEN" \
     https://continuum.example.com/v1/sessions     # {"sessions":[]}
```

That 401 is the check that matters. If `/v1/sessions` returns data without a
token, stop and fix it before going further.

## Which topology?

Both are live on the same domain. Which you get depends on where you run the
control plane.

### (a) Control plane on AWS — the simple one

The agent runs on the EC2 box. Your phone connects straight to it.

```bash
# on the box, over SSM
continuum run "audit this repo" --server http://127.0.0.1:8080 --detach
```

Then open `https://continuum.example.com` on your phone and enter the auth
token. **The relay is not involved and you can ignore it.**

Use this when the agent's work is self-contained.

### (b) Control plane on your laptop — the NAT one

The agent runs on *your machine*, with your files, your keys, your VPN. The
AWS box is only a relay, because your phone cannot reach your laptop.

```bash
# laptop, terminal 1
continuum serve --auth-token "$TOKEN"

# laptop, terminal 2
continuum relay connect https://continuum.example.com \
  --host-token "$CONTINUUM_RELAY_TOKEN"
#   pairing code:  QWER-4821
```

Enter that code on your phone. Use this when the agent needs something only
your laptop has.

> The relay forwards in clear. Its operator — you, here — can read session
> transcripts. That is fine when you own the box, and it is the reason to own
> the box. It is **not** end-to-end encrypted.

## Teardown

```bash
cd deploy/terraform && terraform destroy
```

This releases the Elastic IP, which is the only way to stop paying for it, and
deletes the root volume along with every session journal on it. Snapshot
anything you want to keep first (`continuum session snapshot`).

## Security: what is and isn't protected

Protected:

- **TLS everywhere**, Let's Encrypt, auto-renewing.
- **The control plane requires a bearer token** on `/v1/*` and on the attach
  WebSocket. Only `/health` is open, and it reports nothing but liveness.
- **The relay authenticates both ends** — a shared token for hosts, single-use
  pairing codes for devices.
- **SSH is restricted** to `ssh_cidr`, and SSM Session Manager means you can
  leave port 22 shut entirely.
- **The root volume is encrypted**; secrets land in `/opt/continuum/deploy/.env`
  at mode 600.

Not protected — be clear-eyed:

- **One shared token, no users.** Anyone holding it has full control. There
  are no accounts, no roles, no revocation short of rotating the token and
  restarting.
- **The relay is not end-to-end encrypted.** See above.
- **The control plane container holds the host Docker socket**, which is
  root-equivalent on the box. See `deploy/README.md`.
- **Egress allowlists in a spec are not enforced.** `egress: deny` with an
  empty allowlist *is* enforced (`--network none`); an allowlist needs a
  filtering proxy that this build does not ship. `continuum plan` tells you
  which you are getting.
- **Rotating the auth token** means editing `.env` and
  `docker compose up -d`; sessions survive, attached clients reconnect.
