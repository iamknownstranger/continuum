# Deploying Continuum

Everything needed to run Continuum on one small box: an image, a compose
stack, and a TLS front end. For provisioning that box on AWS, see
[`docs/aws.md`](../docs/aws.md) — this file covers running the stack by hand,
wherever it lives.

## What's here

| File | Role |
|---|---|
| `Dockerfile` | One image, used by both services. Builds for arm64 and amd64. |
| `docker-compose.yml` | control plane + relay + Caddy |
| `Caddyfile` | Automatic HTTPS, and the routing between the two topologies |
| `.env.example` | Every setting, with instructions for generating secrets |

## Run it

```bash
cp deploy/.env.example deploy/.env
# fill in CONTINUUM_DOMAIN, CONTINUUM_ACME_EMAIL, and generate the tokens:
#   openssl rand -hex 32
cd deploy && docker compose up -d --build
```

Point your domain's A record at the box **before** starting, or Caddy's ACME
challenge will fail and you'll be rate-limited while retrying.

Check it: `curl https://your-domain/health` → `{"ok":true,...}`.

## Which topology are you running?

Both are served from the same domain at the same time. The one you get is
decided by *where you run the control plane*, not by configuration.

**(a) Control plane on this box.** Your phone talks to it directly over
HTTPS. Simple, and the relay is not involved — you can ignore it entirely.

**(b) Control plane on your laptop**, behind NAT. It dials out to this box
(`continuum relay connect https://your-domain`), and your phone reaches it
through the relay. Use this when the agent needs your laptop's filesystem,
your SSH keys, or your VPN.

## The Docker socket, and what mounting it costs you

`control-plane` bind-mounts `/var/run/docker.sock` so the `docker` provider
can start agent sandboxes as sibling containers.

Anything that can open that socket can start a privileged container, mount the
host's root filesystem, and act as root on the box. There is no Docker-native
way to grant "may start containers" without also granting "owns this machine".

If you only need the `local` provider, delete both the socket mount and the
`user: root` line from `docker-compose.yml` and the image's non-root user
takes over.

## Updating

```bash
git pull && cd deploy && docker compose up -d --build
```

Session state lives in the `continuum-state` named volume and survives
rebuilds. `docker compose down -v` destroys it — including every session
journal.
