#
# Agent image for the local Docker sandbox provider (ankacloud/sandbox/docker.py).
#
# Build:  docker build -t ghcr.io/tao12345666333/ankacloud-sandbox:1 deploy/docker
#         (docker compose at the repository root builds it for you)
#
# It mirrors what deploy/template/build.py installs for E2B — the CLI staples an
# agent needs before a repo's .agents/setup runs — and bakes ankaloop in, so a
# sandbox container starts `anka serve` in seconds instead of installing it.
# Skills, config.toml and memory are pushed per thread at create time and must
# never be baked in (docs/SKILLS.md §11).

ARG PYTHON_VERSION=3.12

FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM python:${PYTHON_VERSION}-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential ca-certificates curl git jq less ripgrep unzip zip \
      procps psmisc sqlite3 openssh-client nodejs npm \
 && rm -rf /var/lib/apt/lists/*

# Debian has no `gh` package. The keyring is written before the list file so a
# failed download does not leave apt pointing at an unsigned repository.
RUN set -eux; \
    mkdir -p -m 755 /etc/apt/keyrings; \
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli-archive-keyring.gpg; \
    chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends gh; \
    rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /usr/local/bin/uv
RUN uv pip install --system --no-cache ankaloop

# The layout ankacloud writes into: it clones into /home/user/workspace/repo
# and pushes each thread's config to ~/.config/ankaloop. The provider creates
# containers as root with HOME=/home/user, so these stay writable.
RUN mkdir -p /home/user/workspace /home/user/.config/ankaloop

ENV HOME=/home/user \
    PATH="/home/user/.local/bin:${PATH}"
WORKDIR /home/user

# The provider overrides this with an idle command and starts `anka serve`
# itself, after the thread's config.toml exists; the default only keeps a
# plain `docker run` of this image alive for inspection.
CMD ["sleep", "infinity"]
