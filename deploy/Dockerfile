# syntax=docker/dockerfile:1
#
# Continuum control-plane / relay image.
#
# Built for linux/arm64 (a t4g.small is Graviton) but has no arch-specific
# assumptions baked in beyond `dpkg --print-architecture`, so it also builds
# for linux/amd64 -- which is exactly what CI does, since there is no ARM
# builder available there. Build for the real target with buildx, e.g.:
#
#   docker buildx build --platform linux/arm64 -f deploy/Dockerfile -t continuum .
#
# Build context must be the repository root (this Dockerfile COPYs from
# packages/ and clients/, both siblings of deploy/), e.g.:
#
#   docker build -f deploy/Dockerfile -t continuum .
#
# docker-compose.yml (context: ..) does this for you.

ARG PYTHON_VERSION=3.11
ARG DOCKER_CLI_VERSION=27.5.1

# ---------------------------------------------------------------------------
# Stage 1: resolve and install the uv workspace into a venv.
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

# The official uv distroless image is multi-arch; we only ever take the two
# static binaries out of it, so pinning to `latest` here costs us nothing (it
# never reaches the final image) and saves chasing a version tag that may not
# exist yet on whatever day this gets rebuilt.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# The workspace: root lockfile/manifest plus every member package. uv needs
# each member's pyproject.toml (and source, since these are editable workspace
# installs) to resolve, so there isn't a cheaper subset to copy first that
# would still let `uv sync` succeed -- copying everything up front in one
# layer is the honest cost of this being a workspace of five packages rather
# than one project with a vendored dependency list.
COPY pyproject.toml uv.lock ./
COPY packages ./packages

# The web client. Its location is found at runtime by searching upward for
# clients/web/index.html, and CONTINUUM_WEB_ROOT below pins it outright, so a
# single copy at a predictable path is enough.
COPY clients/web ./clients/web

# --frozen: fail rather than silently re-resolve if uv.lock is stale.
# --no-dev: skip pytest/ruff/httpx-for-tests -- this is a runtime image.
RUN uv sync --frozen --no-dev

# The Anthropic backend is an optional extra on continuum-server (kept out of
# the default install so an OpenAI-compatible-only deployment carries no
# vendor SDK). It isn't exposed as a workspace-level extra we can reach with
# `uv sync --extra`, so it's installed directly into the same venv, at the
# version continuum-server's own pyproject.toml asks for. Harmless to install
# even if ANTHROPIC_API_KEY is never set -- the model gateway only imports it
# for specs that bind a role to the `anthropic` provider.
RUN uv pip install --python /app/.venv/bin/python "anthropic>=0.40"

# ---------------------------------------------------------------------------
# Stage 2: runtime.
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime
ARG DOCKER_CLI_VERSION

# curl: kept in the final image (not purged after use) because
# docker-compose.yml's healthchecks run `curl -f http://localhost:<port>/health`
# from inside the container -- there is no daemon-side alternative without
# adding a second tool. ca-certificates: TLS for outbound model-API calls
# (Anthropic, OpenAI-compatible endpoints) and for the docker-cli download
# below.
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# The `docker` CLI only -- no dockerd, no containerd, no runc. The control
# plane's `docker` provider shells out to this binary to run agent sandboxes
# as sibling containers on the host (see docker-compose.yml for the socket
# mount and the tradeoff that comes with it). Docker's static-binary tarball
# bundles the daemon and its dependencies alongside the client, but since this
# is one RUN layer, only the `docker` binary we `mv` out survives into the
# image -- the rest is gone before the layer commits.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) docker_arch='x86_64' ;; \
        arm64) docker_arch='aarch64' ;; \
        *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${docker_arch}/docker-${DOCKER_CLI_VERSION}.tgz" \
        -o /tmp/docker-cli.tgz; \
    tar -xzf /tmp/docker-cli.tgz -C /tmp docker/docker; \
    mv /tmp/docker/docker /usr/local/bin/docker; \
    chmod +x /usr/local/bin/docker; \
    rm -rf /tmp/docker-cli.tgz /tmp/docker; \
    docker --version

# Non-root by default. The control-plane service overrides this back to root
# in docker-compose.yml -- see the comment there for why (it needs the
# mounted host Docker socket, whose group ownership varies host to host).
# The relay has no such need and keeps running as this user.
RUN groupadd --gid 1000 continuum \
    && useradd --uid 1000 --gid continuum --home-dir /app --shell /usr/sbin/nologin --create-home continuum

WORKDIR /app
COPY --from=builder --chown=continuum:continuum /app /app

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    CONTINUUM_WEB_ROOT=/app/clients/web

# Both services (control-plane and relay) run from this one image; compose
# supplies the actual subcommand and flags via `command:`.
EXPOSE 8080 8090

USER continuum
ENTRYPOINT ["continuum"]
CMD ["--help"]
