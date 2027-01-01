<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/readme-banner-dark.png">
    <img alt="ankacloud: The agent you carry around. Every sandbox forgets. Anka doesn't." src=".github/assets/readme-banner-light.png" width="100%">
  </picture>
</p>

<h1 align="center">ankacloud</h1>

<p align="center">
  <a href="LICENSE"><img alt="Apache-2.0" src="https://img.shields.io/badge/license-Apache%202.0-blue.svg"></a>
  <a href="https://github.com/tao12345666333/ankacloud/actions"><img alt="CI" src="https://github.com/tao12345666333/ankacloud/workflows/ci/badge.svg"></a>
  <a href="pyproject.toml"><img alt="Python >= 3.11" src="https://img.shields.io/badge/python-%3E%3D3.11-blue"></a>
  <a href="https://github.com/tao12345666333/ankacloud/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/tao12345666333/ankacloud"></a>
  <a href="https://github.com/tao12345666333/ankacloud/pkgs/container/ankacloud"><img alt="Docker image" src="https://img.shields.io/badge/ghcr.io-ankacloud-2496ED?logo=docker&logoColor=white"></a>
</p>

<p align="center">
  <a href="https://ankacloud.moelove.info"><b>Website</b></a> ·
  <a href="https://ankacloud.moelove.info/zh/">中文</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/README.md">Docs</a> ·
  <a href="https://github.com/tao12345666333/ankacloud/discussions">Discussions</a>
</p>

**Every sandbox forgets. Anka doesn't.**

A self-hosted control plane for coding agents that run in disposable cloud sandboxes — where the
agent keeps its memory, its persona and its skills across every task, and the box is thrown away
afterwards.

One FastAPI process, one SQLite file, no queue, no Redis — single-user by design: one operator,
many threads. The agent doing the work is a stock
[ankaloop](https://github.com/tao12345666333/ankaloop) inside an isolated sandbox, so nothing you
learn here locks you into this platform.

## Why this exists

Most "background agent" products turn into ticket automation: a task goes in, a diff comes out, and
the agent starts every job with amnesia.

ankacloud starts from the opposite end — **the agent's memory and persona are the product**:

- **One memory, continuous across tasks.** A thread you open next week still knows what you decided
  last month. Sandboxes are disposable; memory is not.
- **Persona and skills are pushed in, owned centrally.** SOUL, IDENTITY, `AGENTS.md`, skills,
  commands and hooks live on the control plane and are injected into every sandbox — edit once,
  applies everywhere.
- **The agent is barely modified.** The control plane only commands: thread registry, sandbox
  lifecycle, message relay, memory persistence. The thinking is done by unmodified ankaloop.

That makes it a good fit for the "agent you carry around": open a thread, and it knows who you are,
which repositories matter, and what you already decided — then finishes the job in a fresh, isolated
box.

## Quick start

Try it on your own machine — no cloud sandbox account, no API keys beyond your model:

```bash
git clone https://github.com/tao12345666333/ankacloud && cd ankacloud
docker compose up --build
```

Open <http://127.0.0.1:8000>, add a **Model provider** (any OpenAI-compatible endpoint), then in
**Settings → Sandbox** add a provider of kind **Local Docker** and make it the default. Every
thread then runs in a container on this machine, and its memory still lives in the control plane.
Those sandboxes share your Docker daemon — this path is for local development and single-user use,
not for untrusted code.

Prefer a managed sandbox? Run the control plane alone:

```bash
docker run -d --name ankacloud --restart unless-stopped \
  -p 127.0.0.1:8000:8000 -v ankacloud-data:/data \
  ghcr.io/tao12345666333/ankacloud:1
```

Open <http://127.0.0.1:8000>, then add two things in **Settings**:

1. **Sandbox** → a provider and its API key (E2B by default; Luxor, Runta, GMI Cloud,
   InstaBox, Tensorlake, Daytona, Sandcovery, KookaBox and a self-hosted E2B also work, and Docker needs no key).
2. **Model providers** → any OpenAI-compatible endpoint (OpenRouter, a gateway, your own vLLM) and
   the models you want.

That's it — no environment file to fill in. Everything you need to get running is configured in
the Web UI and stored in SQLite; the remaining environment variables (listen address, the Web API
token, GitHub App credentials) are for unattended installs, and are just a fallback wherever the UI
also owns a value. See [configuration](docs/configuration.md).

Prefer to run it from a checkout, or on a systemd box?

```bash
uv sync --frozen && uv run uvicorn ankacloud.main:app --port 8000   # from a checkout
sudo ./deploy/install.sh                                            # bare metal, systemd
```

More in [deployment](docs/deployment.md).

## What you get

**Runs where it can't hurt you**
- One thread = one cloud sandbox. Code, shell and network all execute there, isolated from each
  other and from the control plane.
- Idle sandboxes pause automatically and resume on the next message; running ones are extended
  before they expire; lost ones are recreated from the control-plane session backup.
- Even when a sandbox is destroyed, the conversation and its event stream replay from the control
  plane.

**State you can see**
- **Board view** — every thread as a card in Todo / In progress / Needs you / Waiting for you /
  Done. Lanes are derived from the last turn, never stored, so they cannot go stale.
- **Home session (Anka)** — a resident agent with no sandbox that answers questions, searches
  memory, reports thread status and dispatches work into threads.
- **Memory panel** — read and edit `MEMORY.md`, `SOUL.md`, `IDENTITY.md` and facts; a dreamer folds
  finished threads back into long-term memory on a timer and on archive.

**Real work, not a demo**
- **Projects** — bind a repo, a sandbox provider, a model provider and shared env/secrets; a thread
  then clones, works on its own branch and opens a PR with `gh pr create`.
- **Credentials that stay out of the box** — the GitHub token is injected provider-side (egress
  proxy on E2B) and the sandbox only sees a placeholder; project secrets follow the same rule
  wherever the runtime supports it. Commit identity and an `Ankacloud-Thread` trailer are written
  for you.
- **Telegram** — talk to the same control plane from your phone, with a separate bot for "thread
  finished" pushes. See [telegram](docs/telegram.md).
- **Skills, MCP servers, schedules** — reusable capability definitions, remote MCP tools, and
  scheduled prompts handled by the home agent.

```
        Web UI / Telegram
                │
                ▼
┌─────────────────────────────────────────────────────┐
│ ankacloud control plane (one process, one SQLite)   │
│ thread registry · sandbox lifecycle · message relay │
│ event fan-out · memory persistence · reconciler     │
│ home agent: answers, dispatches (no sandbox)        │
│ ~/.config/ankaloop = memory / persona / skills      │
└─────────┬─────────────────────────┬─────────────────┘
          │                         │
          sandbox A                 sandbox B (paused)
          anka serve                anka serve
```

## Documentation

- [Docs index](docs/README.md) — every page in one place
- [Configuration](docs/configuration.md) — every setting, what the Web UI owns, the environment
  fallbacks
- [Deployment](docs/deployment.md) — Docker, systemd, public exposure, backups, GitHub App setup
- [Telegram](docs/telegram.md) — the chat channel and completion notifications
- [Architecture](docs/architecture.md) — control plane, memory model, reconciler
- [deploy/README.md](deploy/README.md) — bare-metal systemd operations in detail

## Development

```bash
uv sync --frozen        # install dependencies (uv only; never pip install)
uv run pytest -q        # unit tests, all fakes — no keys or external services
uv run uvicorn ankacloud.main:app --host 127.0.0.1 --port 8000
```

Contributions are welcome — read [CONTRIBUTING.md](CONTRIBUTING.md) for branch naming, test
conventions and the English-only rule. Security issues: see [SECURITY.md](SECURITY.md), never a
public issue. Questions and ideas fit best in
[Discussions](https://github.com/tao12345666333/ankacloud/discussions).

## License

[Apache 2.0](LICENSE)
