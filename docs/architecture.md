# How ankacloud works

```
        Web UI (HTTP/SSE)                     Telegram
                │                                 │
                ▼                                 ▼
┌───────────────────────────────────────────────────────┐
│ ankacloud control plane (one Python process)          │
│                                                       │
│  threads/   sandbox/   events/    memory/             │
│  SQLite     provider   relay      MemoryAPI           │
│  home agent (no sandbox: answers, dispatches)         │
│  reconciler (pause / extend / recreate / archive)     │
│                                                       │
│  ~/.config/ankaloop/ <- single source of truth        │
│                        for memory / persona / skills  │
└───────┬───────────────────────┬───────────────────────┘
        │                       │
        sandbox A               sandbox B (paused)
        anka serve              anka serve
        session=A               session=B
```

## The control plane only commands

One FastAPI process runs the Web API, the memory API, the reconciler and the Telegram polling
loop at the same time, with no database server and no message queue — a single SQLite file is
enough. It never runs the agent loop itself; it does exactly four things:

- **thread registry** — threads, projects, messages, the event log
- **sandbox lifecycle** — create, resume, extend, pause, kill, recreate
- **message relay and event fan-out** — SSE to the browser, edits to Telegram
- **memory persistence** — the memory files every sandbox shares

The agent doing the actual work is a stock
[ankaloop](https://github.com/tao12345666333/ankaloop) inside the sandbox, running `anka serve`
with the thread id as its `session_id`. Skills, persona and `config.toml` are pushed in when the
sandbox starts; memory goes back to the control plane over HTTP.

That split is the reason a skill or a workflow you learn here is not locked into this platform:
the thing answering is ankaloop, unmodified.

## The home agent

A resident session that needs no sandbox (`ankacloud/home/`). It answers questions, looks things up
in memory, searches the web, reports thread status, and dispatches work with `create_thread` /
`send_to_thread`. It is the default responder on Telegram when no thread is current, and it owns
scheduled tasks.

Because it lives inside the control plane it also has **no shell**: it can read memory and thread
state, not run commands. Work that needs a shell goes to a sandbox thread — which is the point of
the split, and the reason the home agent can be trusted with dispatch.

New session (`/clear`) drops its conversation context while keeping long-term memory.

## Board view

Every thread is a card in one of five lanes: **Todo**, **In progress**, **Needs you** (the last
turn failed), **Waiting for you** (the agent answered) and **Done**. The lane is derived from the
thread's last turn on every read — it is never stored, so it cannot go stale.

## Memory model

The control plane owns `ANKACLOUD_CONFIG_DIR` (`~/.config/ankaloop` by default) and that directory
is the single source of truth for:

- `MEMORY.md` — consolidated long-term memory, shared by every thread
- `SOUL.md` / `IDENTITY.md` — persona
- `skills/`, `commands/`, `hooks/`, `agents/`, `AGENTS.md` — reusable capability definitions
- `memory.db` — facts and the searchable event log

A sandbox reads and writes that memory through an HTTP memory API, authenticated with
`HMAC(token, thread_id)`. So:

- **one memory, continuous across tasks** — a thread you open next week still knows what you
  decided last month;
- **per-thread isolation** — a sandbox can read its own thread's notes plus global memory and the
  persona (read-only), and write only into its own namespace;
- **no leak into the agent's prompt** — a sandbox cannot read other threads' raw event logs;
- **archiving folds conclusions back** — archiving a thread triggers a dreamer pass that
  consolidates what it learned into the global MEMORY.md.

The dreamer also runs on a timer (`DREAM_INTERVAL_MINUTES`), so long conversations get compacted
without archiving anything.

## Image attachments

A Web message can carry up to 4 images (PNG, JPEG, WebP or GIF, 8 MB each).
`POST /api/threads/{id}/messages` accepts them as base64 data URLs alongside `content`:

```json
{"content": "what is in this screenshot?",
 "images": [{"name": "shot.png", "data": "data:image/png;base64,..."}]}
```

The control plane sniffs the real image type (the declared MIME is ignored), stores each image
in the `attachments` table (the `user.message` event carries only metadata, never the bytes) and
serves them at `GET /api/attachments/{id}` for the Web UI — thumbnails, replay and the full-size
link; `?t=` works like the event stream. The Web UI accepts images via the attach button, paste
and drag-and-drop.

Delivery is native multimodal input, not a description of the image:

- a **sandbox thread** passes the images as content blocks on the ankaloop prompt
  (`session.prompt_stream(text, images=[{"data": "<base64>", "mime_type": "image/png"}])`);
- the **Home session** does the same on its embedded `agent.run(text, images=...)`.

ankaloop stores the images in the session history as canonical blocks, so later turns and a
model switch still have them. Whether the model actually receives an image follows ankaloop's
capability gate: the model's `supports_images` setting wins, then models.dev input modalities,
and unknown models default to text-only — a text-only target gets the placeholder
`(image omitted: model does not support images)` instead of a provider 400. The per-model
**images: auto / yes / no** select in the Web provider form writes `supports_images` into
`[chat.model_config]` (for both the sandbox `config.toml` and the Home agent).

`read_file` inside a sandbox supports images the same way: reading a PNG/JPEG/GIF/WebP returns
the image block with the tool result, so the model sees it when it supports images. Telegram
photos are not handled yet (the channel routes text only), and steering messages stay text-only
in the Web UI.

## Sandbox lifecycle

The reconciler ticks every minute:

| State | Action |
| --- | --- |
| turn running | extend the sandbox timeout so a long turn is not reaped |
| idle | pause after `IDLE_PAUSE_MINUTES` (resume is automatic on the next message); a provider without `pause` is killed instead |
| paused | kill after `PAUSED_KILL_HOURS` — paused snapshots still cost money, and the session is already backed up |
| lost | recreate from the control-plane session backup |
| archived | make sure no sandbox leaked past `archive()` |

Once every ten minutes it also terminates sandboxes no thread points at (an archived thread whose
kill failed, a create that never recorded its id, a database restored from backup). Providers that
cannot enumerate their sandboxes are skipped.

Sandboxes are disposable by design: destroying one loses nothing but the time to recreate it.

A turn's terminal events are its readiness signal. The control plane publishes them after the
worker has finished its backup, released the per-thread lock and unregistered the turn task, so a
client may send the next message as soon as it observes `assistant.message` (successful completion),
`turn.error` or `turn.cancelled`. `turn.complete` is the agent stream's completion frame, not the
readiness signal. Recovery from an interrupted control plane publishes the same readiness events.
Clients must not treat streaming chunks or a stale `agent_state` snapshot as readiness, and an
actually running turn still rejects another message with **409**.

## Sandbox providers

The control plane asks a provider for **capabilities** rather than assuming E2B's. A runtime that
cannot pause still works (its idle sandboxes are killed and recreated), and one that cannot inject
network rules gets project secrets as environment variables instead. The catalogue lives in
`ankacloud/sandbox/catalog.py` and drives both the runner and the Web UI form.

For an existing thread, `GET /api/threads/{thread_id}/files/{path}` returns **400** for an invalid
path, **409** if the sandbox is not running and **404** if the provider reports a missing file.
Connection failures and other read errors, including permission failures, return **502** with
a short message that omits provider details.

Verified today: **E2B** (cloud and self-hosted), **Luxor**, **Runta**, **GMI Cloud**,
**InstaBox**, **Tensorlake**, **Daytona**, **Sandcovery**, and **Docker** — one local container per thread, the zero-account
way to try the project. A self-hosted E2B is declared as a custom provider and is presented as unverified,
because that exact deployment has not been exercised here.

GMI differs from the others in one way worth knowing before wiring it: a sandbox is launched from a
**template** (there is no base-image start) and the machine size is fixed by that template's
product — a launch-time product override is rejected, so the provider declares no `sizing`
capability and a project's vCPU/RAM do not apply. Commands run as root with the data plane's own
`HOME` (`/workspace`); the adapter pins `HOME=/home/user` and creates that directory at create time,
because the agent layout (`.config/ankaloop`, the repo checkout, the git identity) assumes it.

InstaBox runs one Firecracker microVM per thread and keeps memory and processes across
suspend/resume, so it declares `pause`; its login user's home is `/data/home`, so the adapter
creates `/home/user` (owned by the guest user) and pins `HOME`/`XDG_CONFIG_HOME` there for every
command. A machine auto-pauses after 30 idle minutes; while a turn runs the adapter renews an
activity lease so a silent model call does not park it, and a one-day `deleteAfterSeconds` is the
backstop for a lost control-plane row. Port URLs come from the publish call
(`https://<port>-<id>.instabox.tech`) and stay stable across suspend/resume. On the free plan the
account allows one machine at a time (and one running); a paused machine keeps that slot, so a
second thread's create fails with `429 quota_exceeded` until the first machine is deleted or the
plan is upgraded. The orphan sweep only considers machines named `ankacloud-*`, leaving the user's
own InstaBox machines alone.

Tensorlake runs one cloud-hypervisor microVM per thread and keeps memory, filesystem and
running processes across suspend/resume, so it declares `pause`; its examples are created as
**named** sandboxes, the only kind that can suspend. Its login user `tl-user` has home
`/home/tl-user`, so the adapter creates `/home/user` (owned by that user) and pins
`HOME`/`XDG_CONFIG_HOME` there for every command. Commands run over the sandbox management host's
`/api/v1/processes/run` SSE stream; files use `/api/v1/files`. The agent port 8080 is exposed as a
public user port (Tensorlake's proxy auth header is `Authorization`, which would collide with
`anka serve`'s own bearer key; the agent API still requires its `ANKA_API_KEY`, and the flag is
sandbox-wide, so ports exposed via `/portal/` are public too). The orphan sweep only considers
sandboxes named `ankacloud-*`, leaving the user's own Tensorlake sandboxes alone. `timeout_secs` is
an idle threshold and cannot be patched after create, so `set_timeout()` keeps a running turn's
sandbox awake with a proxied management call. On the Free plan only one sandbox can be running at
a time (suspended ones do not count) and each sandbox is limited to 1 vCPU / 1 GB.

Daytona runs one microVM per thread, created persistent so pause/resume works (files, memory and
running processes survive; verified with a background `http.server`). The sandbox runs as root with
home `/root`, so the adapter creates `/home/user` and pins `HOME`/`XDG_CONFIG_HOME` there for every
command and for `anka serve`. Commands, files and process logs go through the sandbox's toolbox
proxy (`toolbox_proxy_url` from the sandbox record) with the same API key as the control plane;
`anka serve` is installed with uv at create time. Lifetime is a wall-clock timeout with
`on_timeout=pause`, patched by `set_timeout()` while a turn runs; a paused sandbox resumes on the
next message (`connect()`) and on incoming traffic (`wake_on_request`). Ports are exposed with
`PUT /sandboxes/{id}/ports/{port} {"public": true}` and return a stable
`https://<port>-<uuid>.<domain>/` URL (public like Tensorlake's user ports; the agent API still
requires its own key). Every sandbox carries the `ankacloud=1` label and this control plane's
instance id (`ankacloud_instance`); the orphan sweep only considers `ankacloud-*` sandboxes tagged
with this instance, leaving the user's own sandboxes and another control plane's sandboxes alone.
Sandboxes are sized per create in CPU cores (1 core = 2 vCPU) and MiB.

Sandcovery is a router in front of many providers: a create names a slug (`sandcovery/2x4` by
default) and Sandcovery ranks the candidates by price, start latency or uptime and falls back to
the next when a create fails. Commands, files, ports, pause/resume and TTL extension all go
through `https://www.sandcovery.com/api/v1`. The slug fixes the machine size, so the provider
declares no `sizing`. Its agent port is reached through the sandbox's own host on
`sandcovery.app` with a per-port `machine_token` in `X-Sandcovery-Preview-Token` (the token stays
valid until the box is deleted); a routed provider that cannot pause answers `422 unsupported`.
The adapter creates `/home/user` owned by the login user (unprivileged routed providers get a
`sudo chown`), pins `HOME`/`XDG_CONFIG_HOME` there and installs `git` and `curl` in the bootstrap
when the image lacks them. Agent calls repeat the sandbox key in `X-API-Key` because some routed
preview proxies (InstaBox) drop `Authorization`, and an exec rejected by a provider's foreground
limit is retried with the timeout the error names. Sandboxes are named `ankacloud-<instance>-*`
where the instance segment is derived from this control plane's instance id; the orphan sweep only
considers that prefix, leaving the user's own sandboxes, another control plane's sandboxes and
legacy untagged ones alone.

Docker is a local runtime, not an isolation boundary: containers share the host kernel and its
Docker daemon. It publishes only the agent port, so `/portal/` preview URLs are unavailable, and it
places sandboxes on the control plane's own Docker network when the control plane runs in a
container (the compose stack). On a host-run control plane it uses Docker's bridge, publishes the
agent port on loopback and reaches the host as `host.docker.internal` — which is why such a
deployment has to listen on a non-loopback interface for the memory API to be reachable.

## GitHub

Per project, the agent clones the repo, works on its own branch and opens a PR with
`gh pr create`. Credentials come from a GitHub App **user token** (refreshed automatically, commits
attributed to you) or a PAT. The token never enters the sandbox: the provider's egress proxy
injects it for the hosts that need it, and the sandbox only sees a placeholder.

Commit identity and the `Ankacloud-Thread` trailer are written by the control plane into a
`.gitconfig` plus a `prepare-commit-msg` hook, so every commit is traceable to a thread without the
agent having to remember anything.

## Package layout

```
ankacloud/
  main.py       app wiring, lifespan, web auth middleware
  threads.py    session state machine, turn lifecycle
  runner.py     creates the sandbox and drives one turn
  reconciler.py pause / extend / recreate / archive / orphan sweep
  store.py      SQLite: threads, events, providers, settings
  events.py     event bus + SSE fan-out
  sandbox/      provider catalogue + E2B / Docker / Luxor / Runta / GMI / InstaBox / Tensorlake / Daytona / Sandcovery, lifecycle settings
  memory/       memory API, profile push, dreamer
  home/         the resident home agent and its tools
  channels/     Telegram channel, completion notifications
  github/       App/OAuth credentials, bootstrap, commit trailers
  projects.py   repository + shared env/secrets
  providers.py  LLM providers and their models
  settings.py   settings the Web UI owns (env as fallback)
  web/          routes + the no-build frontend (static/)
deploy/         systemd, nginx, docker-compose, env template
```

See [CONTRIBUTING.md](../CONTRIBUTING.md) for conventions and
[configuration.md](configuration.md) for every setting.