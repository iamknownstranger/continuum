#!/usr/bin/env bash
#
# One-command bring-up of Continuum on a fresh EC2 instance.
#
#   curl -fsSL https://raw.githubusercontent.com/iamknownstranger/continuum/main/deploy/bootstrap.sh | sudo bash
#
# Written for a box you created by hand (so Terraform's user_data never ran).
# It installs Docker, clones the repo, invents the secrets, and starts the
# stack behind HTTPS.
#
# No domain needed. The instance's public IP is turned into a real DNS name
# via sslip.io (1.2.3.4 -> 1-2-3-4.sslip.io), which is enough for Let's
# Encrypt to issue a genuine certificate -- so your phone gets a green padlock
# rather than a scary warning, without buying anything.
#
# Overridable:
#   PUBLIC_IP=x.x.x.x   skip metadata lookup
#   ACME_EMAIL=you@...  where Let's Encrypt sends expiry warnings
#   REPO_REF=main       branch or tag to deploy
#   NO_TLS=1            plain HTTP on :8080, no Caddy (fast smoke test only)
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/iamknownstranger/continuum.git}"
REPO_REF="${REPO_REF:-main}"
APP_DIR="${APP_DIR:-/opt/continuum}"

log() { printf '\n\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run me with sudo"

# --------------------------------------------------------------------------
# Packages. AL2023 and Ubuntu are both plausible on a hand-made box.
# --------------------------------------------------------------------------
log "installing docker and git"
if command -v dnf >/dev/null 2>&1; then
    dnf install -y docker git >/dev/null
    dnf install -y docker-compose-plugin >/dev/null 2>&1 || true
elif command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq docker.io git docker-compose-v2 >/dev/null 2>&1 \
        || apt-get install -y -qq docker.io git >/dev/null
else
    die "no dnf or apt-get; unsupported AMI"
fi

systemctl enable --now docker >/dev/null 2>&1 || true
usermod -aG docker ec2-user 2>/dev/null || usermod -aG docker ubuntu 2>/dev/null || true

# The compose plugin is not packaged everywhere. Fall back to the upstream
# static binary, matched to this machine's architecture (t4g is aarch64).
if ! docker compose version >/dev/null 2>&1; then
    log "installing the docker compose plugin from upstream"
    mkdir -p /usr/libexec/docker/cli-plugins
    curl -fsSL "https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-$(uname -m)" \
        -o /usr/libexec/docker/cli-plugins/docker-compose
    chmod +x /usr/libexec/docker/cli-plugins/docker-compose
    docker compose version >/dev/null || die "compose still unavailable"
fi

# --------------------------------------------------------------------------
# Swap. A t4g.small has 2 GiB, and the image build (uv resolving a five-package
# workspace) is the peak. Swap costs a little disk and turns a possible OOM
# kill into a slow build.
# --------------------------------------------------------------------------
if [ ! -f /swapfile ] && [ "$(free -m | awk '/^Mem:/{print $2}')" -lt 4000 ]; then
    log "adding 2G swap (small instance, the image build is memory-hungry)"
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# --------------------------------------------------------------------------
# Public IP -> hostname. IMDSv2 is the default on newer instances, so ask for
# a token first; IMDSv1 still answers without one.
# --------------------------------------------------------------------------
if [ -z "${PUBLIC_IP:-}" ]; then
    log "asking instance metadata for the public IP"
    IMDS_TOKEN="$(curl -fsSL -X PUT "http://169.254.169.254/latest/api/token" \
        -H "X-aws-ec2-metadata-token-ttl-seconds: 300" --max-time 5 2>/dev/null || true)"
    PUBLIC_IP="$(curl -fsSL --max-time 5 \
        ${IMDS_TOKEN:+-H "X-aws-ec2-metadata-token: $IMDS_TOKEN"} \
        http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null || true)"
fi
[ -n "${PUBLIC_IP:-}" ] || die "could not determine the public IP; re-run with PUBLIC_IP=x.x.x.x"

DOMAIN="${PUBLIC_IP//./-}.sslip.io"
ACME_EMAIL="${ACME_EMAIL:-admin@${DOMAIN}}"
log "public IP ${PUBLIC_IP}, using hostname ${DOMAIN}"

# --------------------------------------------------------------------------
# Code + configuration.
# --------------------------------------------------------------------------
log "fetching ${REPO_REF}"
if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" fetch --depth 1 origin "$REPO_REF"
    git -C "$APP_DIR" checkout -q "$REPO_REF"
    git -C "$APP_DIR" reset -q --hard "origin/$REPO_REF"
else
    rm -rf "$APP_DIR"
    git clone -q --branch "$REPO_REF" --depth 1 "$REPO_URL" "$APP_DIR"
fi

cd "$APP_DIR/deploy"

# Secrets are generated once and then reused, so re-running this script does
# not silently invalidate the token already saved on your phone.
if [ -f .env ] && grep -q '^CONTINUUM_AUTH_TOKEN=.\+' .env; then
    log "keeping the existing tokens in deploy/.env"
    AUTH_TOKEN="$(grep '^CONTINUUM_AUTH_TOKEN=' .env | cut -d= -f2-)"
    RELAY_TOKEN="$(grep '^CONTINUUM_RELAY_TOKEN=' .env | cut -d= -f2-)"
else
    log "generating tokens"
    AUTH_TOKEN="$(openssl rand -hex 32)"
    RELAY_TOKEN="$(openssl rand -hex 32)"
fi

cat > .env <<ENV
CONTINUUM_DOMAIN=${DOMAIN}
CONTINUUM_ACME_EMAIL=${ACME_EMAIL}
CONTINUUM_AUTH_TOKEN=${AUTH_TOKEN}
CONTINUUM_RELAY_TOKEN=${RELAY_TOKEN}
ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY:-}
OPENAI_API_KEY=${OPENAI_API_KEY:-}
ENV
chmod 600 .env

# --------------------------------------------------------------------------
# Up. The first build is slow on two ARM cores -- five to ten minutes is
# normal, and almost all of it is `uv sync`.
# --------------------------------------------------------------------------
log "building and starting (first build takes 5-10 min on a t4g.small)"
COMPOSE=(docker compose)
if [ "${NO_TLS:-0}" = "1" ]; then
    # The base compose file only *exposes* 8080 to the internal network, since
    # normally Caddy is the only thing that should reach it. The overlay
    # publishes it on the host instead.
    COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.no-tls.yml)
    "${COMPOSE[@]}" up -d --build control-plane
    URL="http://${PUBLIC_IP}:8080"
else
    "${COMPOSE[@]}" up -d --build
    URL="https://${DOMAIN}"
fi

log "waiting for the control plane to report healthy"
for _ in $(seq 1 60); do
    if "${COMPOSE[@]}" exec -T control-plane curl -fsS http://localhost:8080/health >/dev/null 2>&1; then
        break
    fi
    sleep 5
done

"${COMPOSE[@]}" exec -T control-plane curl -fsS http://localhost:8080/health \
    || die "control plane never came up. Logs: cd $APP_DIR/deploy && docker compose logs"

cat <<DONE

  ------------------------------------------------------------------
  Continuum is up.

    open on your phone:   ${URL}
    auth token:           ${AUTH_TOKEN}

  The phone will ask for the token the first time and remember it.

  Start a session to attach to:

    cd ${APP_DIR}/deploy
    docker compose exec control-plane \\
      continuum run "say hello" --server http://localhost:8080 \\
      --token ${AUTH_TOKEN} --detach

  Useful:
    docker compose logs -f          # what is happening
    docker compose ps               # what is running
    cat ${APP_DIR}/deploy/.env      # the tokens again

  If the page does not load, the security group is the usual cause:
  ports 80 and 443 must be open to 0.0.0.0/0 for Let's Encrypt and
  for your phone.
  ------------------------------------------------------------------

DONE
