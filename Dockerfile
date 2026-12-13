#
# ankacloud control plane image. Build:  docker build -t ankacloud .
# Run:  docker run -d -p 8000:8000 -v ankacloud-data:/data --env-file .env ankacloud
# Released images are published to ghcr.io/tao12345666333/ankacloud on every GitHub release.

ARG PYTHON_VERSION=3.12

FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM python:${PYTHON_VERSION}-slim AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first so source-only changes reuse the cached layer.
COPY pyproject.toml uv.lock LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY ankacloud ./ankacloud
RUN uv sync --frozen --no-dev --no-editable --no-cache

FROM python:${PYTHON_VERSION}-slim
ARG VERSION=dev
LABEL org.opencontainers.image.title="ankacloud" \
      org.opencontainers.image.description="Control plane for running ankaloop agents in cloud sandboxes" \
      org.opencontainers.image.source="https://github.com/tao12345666333/ankacloud" \
      org.opencontainers.image.url="https://ankacloud.moelove.info" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}"

# git + ca-certificates: ankaloop hooks and GitHub helpers shell out to git over HTTPS.
# curl + the docker CLI: the local Docker sandbox provider (sandbox/docker.py) drives
# the daemon whose socket a deployment mounts; the CLI is the provider's whole
# interface, so the image has to carry it.
ARG DOCKER_CLI_VERSION=
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends git ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    case "$(dpkg --print-architecture)" in \
      amd64) cli_arch=x86_64 ;; \
      arm64) cli_arch=aarch64 ;; \
      *) echo "no Docker CLI for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    base="https://download.docker.com/linux/static/stable/${cli_arch}"; \
    version="${DOCKER_CLI_VERSION:-$(curl -fsSL "${base}/" | grep -o 'docker-[0-9.]*\.tgz' | sed 's/^docker-//; s/\.tgz$//' | sort -V | tail -1)}"; \
    curl -fsSL "${base}/docker-${version}.tgz" | tar -xz -C /usr/local/bin --strip-components=1 docker/docker; \
    docker --version; \
    useradd --system --uid 10001 --create-home --home-dir /data --shell /usr/sbin/nologin ankacloud

COPY --from=builder --chown=ankacloud:ankacloud /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    HOME=/data

USER ankacloud
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8000

# /api/health sits behind the optional bearer token, so send it when set.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as u; t = os.environ.get('ANKACLOUD_WEB_TOKEN'); u.urlopen(u.Request('http://127.0.0.1:' + (os.environ.get('ANKACLOUD_PORT') or '8000') + '/api/health', headers={'Authorization': 'Bearer ' + t} if t else {}), timeout=4)"]

# The DB (./ankacloud.db) and agent config (~/.config/ankaloop) default into /data via
# WORKDIR and HOME. Listen on all interfaces unless ANKACLOUD_HOST is set (an empty value
# from an env file counts as unset).
CMD ["sh", "-c", "export ANKACLOUD_HOST=\"${ANKACLOUD_HOST:-0.0.0.0}\"; exec ankacloud"]
