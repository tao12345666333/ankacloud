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
</p>

A **single-user** "agent-in-sandbox" control plane (FastAPI + SQLite).

You create threads in the Web UI, and each thread maps to an **ankaloop** agent running in an
**isolated cloud sandbox** ([E2B](https://e2b.dev) by default) that does coding, web scraping, API
calls and similar work. There is also a sandbox-free **Home session** (the home agent) that
answers questions, looks things up in memory, and dispatches work.

```
You send a message in the Web UI
        │
        ▼
┌──────────────────────────────────────────────────┐
│  ankacloud control plane (single FastAPI process)│
│  does only: thread registry · sandbox lifecycle  │
│             message relay · event fan-out        │
│             memory persistence                   │
└───────────────┬──────────────────────────────────┘
                │ HTTPS (get_host + traffic token + ANKA api key)
                ▼
        ┌────── sandbox A (one per thread) ──────┐
        │ anka serve · isolated FS / shell / net │
        │ memory via HttpMemoryManager, back to  │
        │ the control plane over HTTP            │
        └────────────────────────────────────────┘
```

## Why ankacloud

Unlike products that turn "background coding agents" into **ticket automation** (Replicas, Warren
and friends), ankacloud starts from treating the **agent's long-term memory and persona** as
first-class citizens:

- **One memory, continuous across tasks**: a single agent remembers what you did in every thread,
  the decisions you made, the preferences you wrote down — instead of starting from scratch in a
  fresh sandbox each time.
- **Persona and skills are injected by the control plane**: SOUL, IDENTITY, skills, commands,
  hooks and AGENTS.md are owned by the control plane and pushed into every sandbox, so one edit
  applies everywhere. Skills are created in the Web **Skills** panel (or by the home agent through
  the built-in `skill-creator`; both write the same file and never touch the database) and
  attached to a thread via ⋯ → Skills.
- **The agent itself is barely modified**: the control plane only commands, and the work is always
  done by a stock [ankaloop](https://github.com/ankaloop) inside the sandbox, so the agent skills
  you learn do not lock you into this platform.

This direction makes ankacloud a good fit for a **personal or small-team "agent you carry around"**:
open a thread in the Web UI, and the agent knows who you are, which repositories matter to you, and
what you decided before, then finishes the job inside an isolated cloud sandbox.

## Key features

- **One thread = one cloud sandbox**: code, shell and network all execute inside the sandbox,
  isolated from each other.
- **The control plane only commands**: it does not run the task agent loop, only thread
  registration, sandbox lifecycle, message relay, event stream fan-out and memory persistence; the
  real agent is a nearly unmodified ankaloop inside the sandbox.
- **Board view**: every thread as a card in one of five lanes — Todo, In progress, Needs you (the
  last turn failed), Waiting for you (the agent answered) and Done — so the state of all work is
  readable at a glance. The lane is derived from the thread's last turn, never stored.
- **Lifecycle automation**: idle sandboxes pause automatically and resume on the next message
  (saving E2B quota); running sandboxes are extended before they expire; lost sandboxes are
  recreated automatically; the session is backed up to the control plane at any time.
- **Single source of truth for long-term memory**: the control plane owns the
  `~/.config/ankaloop/` memory directory, and the agent inside the sandbox reads and writes that
  same memory through an HTTP memory API. Each thread has its own memory scope (isolated per
  thread), and archiving a thread folds its conclusions back into global memory — see dreamer
  below.
- **Manageable memory and persona**: the Web UI's Memory panel lets you view and edit MEMORY.md /
  SOUL.md / IDENTITY.md and facts; dreamer periodically consolidates events back into the global
  MEMORY.md.
- **Home session (home agent)**: a resident session built into the control plane that runs without
  a sandbox; it can query memory and thread status, search the web, and dispatch work with
  `create_thread` / `send_to_thread`. New session clears its context while keeping long-term memory.
- **Survives sandbox loss**: even when a sandbox is destroyed, the conversation history and event
  stream can still be replayed from the control plane.
- **Projects and GitHub bootstrapping**: configure `repo_url`, environment variables, machine size
  and a default LLM provider for a repository, and one thread can then clone the repo, work on its
  own branch and open a PR with `gh pr create`. The real GitHub token never enters the sandbox (it
  is injected by the E2B egress proxy).

## Architecture at a glance

```
        Web UI (HTTP/SSE)
                │
                ▼
  ┌──────────────────────────────────────────────────┐
  │ ankacloud control plane (single Python process)  │
  │                                                  │
  │  threads/  sandbox/  events/   memory/           │
  │  SQLite    E2B       relay     MemoryAPI         │
  │  home agent (no sandbox: answers, dispatches)    │
  │                                                  │
  │  ~/.config/ankaloop/ ← single source of truth    │
  │                        for memory/persona/skills │
  └───────┬──────────────┬─────────────┬─────────────┘
          │              │             │
      sandbox A      sandbox B      sandbox C (paused)
       anka serve     anka serve     anka serve
       session=A      session=B
```

- **Control plane** (the `ankacloud` Python package): one process runs FastAPI (Web API + memory
  API), the reconciler and Telegram polling at the same time, with no external dependencies such as
  a database or a message queue (a single SQLite file is enough). Two channels: the Web UI and
  Telegram (see [below](#telegram-channel)).
- **Home agent** (`ankacloud/home/`): an ankaloop agent embedded in the control plane and opened in
  the Home session. It has no shell and is not inside a sandbox; it is responsible for default
  answers, thread status lookups, dispatching work and scheduled tasks.
- **Agent inside the sandbox**: `anka serve`, with the thread_id used directly as ankaloop's
  `session_id`; skills and config are pushed in when the sandbox starts, and memory goes back to
  the control plane through the HTTP memory backend.
- **Reconciler**: a periodic background task responsible for idle pausing, extending timeouts,
  recreating lost sandboxes and lazy archiving.

## Quick start (local development)

Requirements: Python ≥ 3.11, with [uv](https://github.com/astral-sh/uv) as the only toolchain.

```bash
uv sync --frozen        # install dependencies (including the dev group, from uv.lock)
uv run pytest -q        # run the tests (all unit tests with fakes, no external services or keys)
uv run uvicorn ankacloud.main:app --host 127.0.0.1 --port 8000
```

Once the service is up:

```bash
curl http://127.0.0.1:8000/api/health    # → {"ok": true}
```

Open <http://127.0.0.1:8000> in a browser to use the Web UI (create threads, send messages, watch
streaming output, manage Projects, the Memory panel, the Providers panel, and **Anka** — the home
session at the top of the sidebar; its id, routes and API stay `home`). The sidebar lists threads
grouped under their project (each group tinted with the project's color, set in Settings →
Projects), or flat with the project on every row; the toggle next to the search box switches.

To use it from Telegram, also set `TELEGRAM_BOT_TOKEN` + `TELEGRAM_ALLOWED_USER_IDS` (see
[Telegram channel](#telegram-channel)).

> Empty secrets are enough to run the unit tests and start the Web UI; actually creating sandboxes
> and calling an LLM requires `E2B_API_KEY`, `OR_KEY` and `OR_MODEL` (see below).

## Environment variables

All configuration comes from environment variables (`ankacloud/config.py` calls `load_dotenv()` to
read `.env`; real environment variables take precedence over `.env`). Template:
[deploy/env.example](deploy/env.example).

Required:

| Variable | Description |
| --- | --- |
| `E2B_API_KEY` | API key for the [E2B](https://e2b.dev) cloud sandbox |
| `OR_KEY` | LLM key (OpenRouter, or any OpenAI-compatible endpoint) |
| `OR_URL` | Base URL of the LLM endpoint, e.g. `https://openrouter.ai/api/v1` (a root URL or a full `/chat/completions` also works; the control plane normalizes it) |
| `OR_MODEL` | Model name, e.g. `openai/gpt-4o`, `anthropic/claude-sonnet-4` |

> These are only fallbacks: once you configure a provider in the Web Providers panel (as a global
> default, or per project), the sandbox, the home agent and the memory-consolidation dreamer all
> prefer the configuration stored in the database, and `OR_*` only applies when there is no global
> default provider.

Common optional variables:

| Variable | Default | Description |
| --- | --- | --- |
| `ANKACLOUD_HOST` / `ANKACLOUD_PORT` | `127.0.0.1` / `8000` | Listen address / port |
| `ANKACLOUD_DB` | `./ankacloud.db` | Path to the SQLite database |
| `ANKACLOUD_WEB_TOKEN` | empty (no auth) | Bearer token for the Web API; **leaving it empty is for local development only** |
| `IDLE_PAUSE_MINUTES` | `10` | Idle minutes before a sandbox is paused |
| `PAUSED_KILL_HOURS` | `24` | Hours after pausing before a sandbox is destroyed (note that paused snapshots are still billed) |
| `E2B_TEMPLATE` | empty (E2B's official base image plus a runtime bootstrap that installs ankaloop) | Name of a custom sandbox template — the image, and the machine size fixed at its build ([deploy/template/build.py](deploy/template/build.py)). It applies whenever it is set; ankacloud still installs and starts ankaloop at create time. Empty means E2B's base image (2 vCPU / 512 MiB). A `template` set on the project takes precedence |
| `E2B_USE_CUSTOM_TEMPLATE` | `0` | Only for a template whose **start command already runs `anka serve`**: ankacloud then installs nothing. Note that a start command does not receive the sandbox's envs (including its `ANKA_API_KEY`), so such a server comes up unauthenticated — prefer `0` and let ankacloud start ankaloop |
| `SANDBOX_VCPU` / `SANDBOX_RAM_MB` | `2` / `2048` | Fallback machine size when neither the project nor the sandbox provider sets one. **Only a provider with the `sizing` capability applies it** (Tenki, Runta); E2B fixes a sandbox's size when its template is built, so there it is only recorded — set `cpuCount` / `memoryMB` when building the template instead ([deploy/template/build.py](deploy/template/build.py) builds `ankacloud-v1`, 2 vCPU / 4 GiB, with the developer toolchain) |
| `SANDBOX_TIMEOUT_SECONDS` | `600` | Lifetime of a single sandbox (seconds); the reconciler extends running sessions |
| `GITHUB_APP_CLIENT_ID` / `GITHUB_APP_CLIENT_SECRET` | empty | GitHub App (OAuth user token, the preferred credential): once set, the Web UI shows "Connect GitHub" and the control plane uses the `ghu_` token for pushes and PRs, refreshing it automatically |
| `GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY_FILE` (or `GITHUB_APP_PRIVATE_KEY`) / `GITHUB_APP_SLUG` | empty | Optional: "⇩ From GitHub" in Projects lists the repositories the App installation can reach and creates projects from them; with OAuth you list repositories with the user token, so these are only needed without authorization or with a PAT alone. Give the private key as a path with `_FILE` (recommended for deployments), or inline the PEM; `GITHUB_APP_SLUG` is used to build the "grant more repositories" link. Setup steps are [below](#configure-a-github-app-credentials--more-projects) |
| `GITHUB_TOKEN` | empty | GitHub PAT (debugging / fallback; used when the GitHub App is not authorized — with both empty you can only clone public repositories) |
| `ANKACLOUD_CONFIG_DIR` | `~/.config/ankaloop` | Single source of truth for memory and skills |
| `ANKACLOUD_PUBLIC_URL` / `ANKACLOUD_MEMORY_TOKEN` | empty | Used by sandboxes to reach the control plane's memory API; with both set, sandbox memory goes through the control plane (isolated per thread), otherwise memory stays local to the sandbox |
| `ANKACLOUD_MEMORY_PUBLIC_URL` | empty | Optional: a separate public address for the sandbox memory callback (falls back to `ANKACLOUD_PUBLIC_URL`). Set it when the UI lives on a private network (e.g. tailscale) and only the memory API is public (e.g. a path-scoped Cloudflare tunnel) |
| `TELEGRAM_BOT_TOKEN` | empty (disabled) | Bot token from BotFather; without it the Telegram channel does not start at all. A value saved in Settings → Telegram takes precedence |
| `TELEGRAM_ALLOWED_USER_IDS` | empty (nobody) | Telegram user ids allowed to use the bot, comma-separated; messages from anyone else are ignored |
| `TELEGRAM_STREAM_INTERVAL_SECONDS` / `TELEGRAM_STREAM_MIN_CHARS` | `1.5` / `40` | Edit interval for streaming replies / new characters needed to trigger an edit |
| `NOTIFY_TELEGRAM_BOT_TOKEN` | empty (no pushes) | Token of the bot used only for completion notifications, separate from the channel bot; without it nothing is pushed. A value saved in Settings → Notifications takes precedence |
| `NOTIFY_TELEGRAM_CHAT_IDS` | empty (no pushes) | Chat ids that receive the notifications, comma-separated (your own user id, or a negative id for a group) |
| `NOTIFY_TELEGRAM_API_BASE` | `https://api.telegram.org` | Optional: address of a self-hosted Bot API server |

## Telegram channel

Talk to the same control plane from Telegram: messages go to the "current thread" (which works in
its own sandbox), and when there is no current thread the home agent answers or dispatches.

**Configuration**: in the Web UI's **Settings → Telegram**, fill in the bot token (BotFather →
`/newbot`) and the Telegram user ids allowed to use the bot (ask @userinfobot; comma-separated).
Saving reloads the channel in place — only changing the token restarts the bot, and editing the
allowlist does not interrupt a running turn; *Check token* on that page calls `getMe` to verify.

You can also configure it through environment variables (`/etc/ankacloud/env`, or a local `.env`),
which suits automated first-time installs; **a value saved in the Web UI wins, the environment
variable is the fallback**:

```bash
TELEGRAM_BOT_TOKEN=123456:AA...
TELEGRAM_ALLOWED_USER_IDS=123456789
```

With neither configured the channel does not start and the Web UI works as usual. For security
only allowlisted users are served and everyone else is silently ignored (no reply); an empty
allowlist means the bot answers nobody.

**Commands**:

| Command | What it does |
| --- | --- |
| `/new [title]` | Create a thread and make it current |
| `/threads` | List recent threads |
| `/switch <id or prefix>` | Switch the current thread |
| `/home [text]` | Leave the current thread and go back to the home agent; with text, asks the home agent once |
| `/status` | Sandbox/agent state of the current thread and the running turn (or the last reply) |
| `/cancel` | Cancel the current turn (with no current thread, cancels the home agent's turn) |
| `/archive` | Archive the current thread (kill the sandbox, consolidate memory) and go back to the home agent |
| `/clear` (or `/reset`) | Start a new home session (cancels a running home turn, keeps long-term memory) |
| `/help` | List the commands |

Just send plain text: with a current thread it goes to that thread (streamed into one message,
finalized when the turn ends); without one it goes to the home agent, which can either answer
itself or dispatch with `create_thread` — a dispatched thread becomes the current one
automatically. Scheduled-task results and thread completion summaries from the home agent are also
delivered to Telegram.

## Completion notifications

Tick **"Notify me on Telegram when a turn finishes"** when creating a thread: every turn of that
thread that ends (completed, failed or cancelled) pushes one Telegram message with the status, the
thread title and its id — plus one line of error text when it failed:

```
✅ Thread finished
Fix login redirect loop
t-1a2b3c4d5e6f · ankacloud
```

Intermediate state (tool calls, progress, streamed output) is never pushed; only the turn's
outcome is. A tool that fails inside a turn is just a tool result the agent works around — the turn
still completes normally.

The push uses **its own bot**, not the Telegram channel's: the channel long-polls its token, and a
slow or failing push sharing that process would compete with the chat replies. The notify bot only
calls `sendMessage` (from a background task), so a failed push is logged and never delays a turn.

Configure it in **Settings → Notifications** (or with `NOTIFY_TELEGRAM_BOT_TOKEN` +
`NOTIFY_TELEGRAM_CHAT_IDS`; values saved in the Web UI take precedence):

- **Bot token**: can be a different bot from the channel's (@BotFather → `/newbot`).
- **Chat ids**: recipients, comma-separated. Your own id is your Telegram user id (ask
  @userinfobot); a group or channel uses a negative id. Send the bot a message once first,
  otherwise Telegram refuses to deliver.

The checkbox is shown even when nothing is configured, but creating the thread is then refused with
a pointer to Settings → Notifications. From Telegram, the home agent can turn the same flag on with
`create_thread(notify_on_complete=true)`.

## Deployment

The control plane is a **long-running process** (the reconciler has to run steadily, and the Web
and memory APIs must always be reachable), so it can live on any small machine, a home NAS, or a
resident E2B sandbox; it needs to be reachable from the public internet (for the Web UI, and for
sandboxes calling back to the memory API).

### Bare metal (systemd, recommended)

<details>
<summary>Show the one-command install</summary>

```bash
sudo ./deploy/install.sh                       # clones into /opt/ankacloud by default
# or point it at a repository/path:
sudo INSTALL_DIR=/srv/ankacloud ./deploy/install.sh git@github.com:<you>/ankacloud.git
```

Then edit `/etc/ankacloud/env` (required: `E2B_API_KEY`, `OR_KEY`, `OR_URL`, `OR_MODEL`) and start:

```bash
sudo nano /etc/ankacloud/env
sudo systemctl enable --now ankacloud
curl http://127.0.0.1:8000/api/health    # {"ok": true}
```

To update: `sudo ./deploy/update.sh` (pulls `origin/main`, runs uv sync, restarts, health-checks and
rolls back automatically on failure).

SSE streaming events work behind both tailscale serve and nginx; see
[deploy/nginx.conf.example](deploy/nginx.conf.example) for a template. More details in
[deploy/README.md](deploy/README.md).

</details>

### Configure a GitHub App (credentials + more projects)

The agent pushes and opens PRs inside the sandbox with a GitHub App **user token**, so the first
deployment needs one App created and authorized once. This is a one-time setup; adding more
repositories to the agent afterwards only means ticking them in the App installation, without
re-authorizing.

1. **Create the App**: GitHub → Settings → Developer settings →
   [GitHub Apps](https://github.com/settings/apps) → New GitHub App.
   - **Callback URL**: `${ANKACLOUD_PUBLIC_URL}/auth/github/callback` (must match the control
     plane's `ANKACLOUD_PUBLIC_URL`, otherwise the OAuth round trip fails with a mismatch).
   - Tick **Request user authorization (OAuth) during installation** and **Expire user
     authorization tokens**; no webhook.
   - Permissions: Contents / Pull requests / Issues / Workflows = Read & write, Metadata = Read.
   - Under "Where can this app be installed" choose Only on this account.
   - Note the **App ID** (top of the App settings page) and the **Client ID** (= `GITHUB_APP_CLIENT_ID`
     in the environment).
2. **Generate a private key**: App settings page → Private keys → Generate a private key, then put
   the downloaded `.pem` on the control-plane machine (e.g. `/etc/ankacloud/github-app.pem`,
   `chmod 600`) and **never commit it**.
3. **Set the environment variables** (`/etc/ankacloud/env`, or `.env` for local development):

   ```bash
   # Required: OAuth user token (this is what makes the "Connect GitHub" button appear)
   GITHUB_APP_CLIENT_ID=Iv1.xxxxxxxx
   GITHUB_APP_CLIENT_SECRET=xxxxxxxx
   # Optional: used by "⇩ From GitHub" in Projects to list repositories (needed without OAuth or with a PAT alone)
   GITHUB_APP_ID=123456
   GITHUB_APP_PRIVATE_KEY_FILE=/etc/ankacloud/github-app.pem
   GITHUB_APP_SLUG=my-ankacloud     # the App's URL slug, used to build the "grant more repositories" link
   ```

   `GITHUB_APP_PRIVATE_KEY` can also hold the PEM contents directly; either form works, and newlines
   inside the PEM may be written as literal `\n`.
4. **Install and authorize**: App settings page → Install App → pick your account → tick only the
   repositories the agent may touch → Install. Then open the Web UI, click "Connect GitHub" in the
   sidebar and complete the OAuth flow; once the sidebar shows `GitHub: <your login>` you are done.
5. **Add more repositories**: Projects panel → "⇩ From GitHub" → "Grant more repositories" (jumps to
   that installation's settings page) → tick repositories → Save → come back and Refresh → select →
   Add selected, which creates one project per repository.

You can run without an App: set `GITHUB_TOKEN` (a fine-grained PAT with Contents / Pull requests
read-write on the target repositories) as a fallback credential. Note that the "⇩ From GitHub"
repository list needs App credentials (a user token, or `GITHUB_APP_ID` plus the private key); a PAT
alone cannot list them.

## Development

```bash
uv sync --frozen          # sync dependencies (run uv lock after changing them)
uv run pytest -q          # run the unit tests
uv run uvicorn ankacloud.main:app --host 127.0.0.1 --port 8000   # start the service locally
```

- Changing dependencies: update `pyproject.toml` and run `uv lock`; never install packages by hand
  with pip.
- Layout: `ankacloud/` (the control-plane Python package: `threads/`, `sandbox/`, `events/`,
  `memory/`, `home/`, `channels/`, `github/`, `projects/`, `providers.py`, `web/`), `deploy/`
  (systemd / nginx / env deployment), `scripts/` (P0 verification scripts).
- When developing this repository inside an ankacloud sandbox, follow [AGENTS.md](AGENTS.md): work
  on a topic branch only, open PRs with `gh pr create --draft`, never touch `main`, and do not
  override the commit identity and trailer that the control plane sets.

## Documentation

- [deploy/README.md](deploy/README.md) — bare-metal systemd deployment, operations, public exposure
  and security notes.
- [CONTRIBUTING.md](CONTRIBUTING.md) — development conventions, branch naming, and testing.
- [SECURITY.md](SECURITY.md) — security model and vulnerability reporting.

## Status and roadmap

The current version is **0.11.x** (see [pyproject.toml](pyproject.toml)). Already shipped: the Web
UI (threads, Projects, SSE streaming output, sandbox file access, GitHub bootstrapping of PRs), the
memory/persona management UI, the memory-consolidation dreamer, the home agent (Home session +
dispatching + New session), per-project LLM providers, MCP servers (sandbox and home agent), and
the Telegram channel (commands, streaming edits, home-agent routing — see
[above](#telegram-channel)). The upstream ankaloop is kept as unmodified as possible.

### Completed

- **v0.4 — open-source readiness**: Apache-2.0 license, contribution and security docs, CI badge,
  roadmap in place.
- **v0.5 — memory as the product**:
  - Memory/persona management UI (view and edit MEMORY.md / SOUL.md / IDENTITY.md / facts).
  - Memory-consolidation dreamer (periodic consolidation + archive-triggered).
  - Memory isolation between threads on demand (per-thread memory scope + fold-back on archive).
  - Home agent (default responder for the Home session, dispatch tools, New session).
  - Per-project LLM provider (api type / model / key / context limit).
- **v0.6 — background agent experience**: sandbox template and machine size take effect at creation
  time; memory writes serialized; Web UI rework (sidebar grouped by project, Settings page, phone
  layout).
- **v0.7 — MCP and Web experience**: MCP servers (bound per thread in the sandbox, with only
  opt-in http servers for the home agent); thread history loaded by window (no longer replaying
  every chunk event).
- **v0.8 — Telegram channel**: a Telegram adapter inside the control plane (long polling with
  `python-telegram-bot`): chat ↔ thread binding, `/new` `/threads` `/switch` `/home` `/status`
  `/cancel` `/archive` `/clear`, streamed message edits, the home agent as default responder and an
  allowlist.
- **v0.8.2 — Telegram panel**: configure the bot token and allowlist in Settings → Telegram (stored
  in SQLite, with environment variables as fallback) with hot reload on save; `check` calls
  `getMe` to verify the token.
- **v0.8.3 — third-party sandbox runtimes**: the sandbox runtime is abstracted as a
  `SandboxProvider` plus a capability catalog (`ankacloud/sandbox/`, see
  `ankacloud/sandbox/catalog.py`), with **Tenki** and **Runta** providers alongside E2B; a runtime
  can be chosen per project and the lifecycle settings can be edited in the Web UI.
- **v0.8.3 — colors**: the Web UI now uses the paper-and-ink palette of
  [moelove.info](https://moelove.info) (paper `#f7f5f0`, ink `#17150f`, terracotta `#b4401f`, dark
  paper `#14130f` / `#e2764c`): the accent color is used only for actions and selection, user
  message bubbles are neutral, and running state uses the accent instead of a warning color; every
  foreground/background pair in both the light and dark themes reaches a contrast ratio of at least
  4.5:1.
- **v0.9 — releases and long turns**: the ankaloop floor tracks the release that keeps a turn's
  event stream alive under a slow consumer (`stream.dropped` instead of a disconnect); a live turn
  may be silent for an hour before it counts as stalled, and a dropped stream gets another ten
  minutes of polling; the Telegram channel never drops a scheduled result because a chat is
  currently on a thread.
- **v0.10 — telling projects apart**: projects have a sidebar color, shown on the group header and
  on every thread in the group, with a Grouped/Flat switch (flat shows the project name and color on
  every row; the choice is kept in the browser). The home agent is called **Anka**. A project's
  machine size is checked against the provider's own bounds when it is saved, and a runtime that
  cannot apply it (E2B fixes the size at image build time) says so in the sandbox setup log instead
  of dropping it silently.
- **v0.11 — pick the model**: a provider now holds a list of enabled models instead of one inline
  model row — each with its own context window, output limit and reasoning effort, one flagged as
  the provider default — and a thread selects its provider and model explicitly (the new-thread
  modal picks "provider — model"; the crumb shows both). The selection travels whole into the
  sandbox config, so custom model names are never sized by ankaloop's heuristics, and the API stays
  backward compatible with the flat model fields. Alongside it, three sidebar fixes: the
  Grouped/Flat switch stays visible in flat mode (it used to disappear and take the way back with
  it), every project's "+" is a real button that opens New thread with that project selected
  (always visible on phones, hover/focus elsewhere), and an empty search says no threads match
  instead of leaving the action buttons looking like results.

### Roadmap (rough order, not done yet)

- **v0.6 — background agent experience** (partially): scheduled automations (cron-triggered
  threads) and the GitHub feedback loop (waking a thread automatically on CI failures / code
  review) have not started. Cost visibility (minutes per thread / estimated spend) is abandoned and
  will not be built.
- **v0.9 — bring your own sandbox**: the provider abstraction and the Tenki / Runta runtimes are
  already in place (see the v0.8.3 entry above). Still to do: a Docker / local sandbox provider, a
  docker compose one-command start (the bare-metal `deploy/install.sh` exists), and on-demand
  prewarming.
- **Telegram scheduled tasks**: create and delete scheduled prompts from Telegram (reusing
  `TelegramScheduleStore` / `TelegramPromptScheduler`); for now schedules can only be created by
  writing `ANKACLOUD_CONFIG_DIR/telegram_schedules.json` directly, and results are delivered to
  Telegram.
- **Telegram groups / forum topics**: bindings are already stored per (chat, topic), but routing
  @mentions of the bot in groups and group policies are not implemented yet.
