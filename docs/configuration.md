# Configuration

Everything you normally need — sandbox providers, model providers, projects, skills, MCP
servers, Telegram, notifications, the memory API — is configured **in the Web UI**
(`http://127.0.0.1:8000` → **Settings**) and stored in SQLite. No environment variable is
required to get a working control plane.

Environment variables are for three narrower jobs:

1. **First-boot automation** — a container or Ansible playbook that should come up already
   configured, without clicking through the UI.
2. **Values that have no UI** — listen address, database path, the Web API token, GitHub App
   credentials, per-turn budgets.
3. **A fallback** — for every setting the Web UI also owns, the stored value wins; the environment
   variable is only read while nothing is stored. Remove the row in the UI and the old env value
   applies again.

The template is [`deploy/env.example`](../deploy/env.example), with every variable commented;
`deploy/install.sh` copies it to `/etc/ankacloud/env`. Real environment variables take precedence
over a `.env` file (`ankacloud/config.py` calls `load_dotenv()` without overriding).

> `deploy/env.example` must list every variable `ankacloud/config.py` reads — a test enforces it.
> Add new variables there, not only in this document.

## Precedence

```
Web UI (SQLite)  →  environment variable  →  built-in default
```

Two consequences worth knowing:

- Saving a value in the UI applies **immediately** for everything the control plane reads per
  request (LLM provider, sandbox provider, lifecycle timings, Telegram, notifications, memory
  token). It does **not** retroactively change sandboxes that already exist — a sandbox gets its
  model/credentials at creation time, so a running sandbox picks up a new provider only when it is
  recreated.
- Where a panel can tell the difference, it says so: the Sandbox form marks a field that is still
  falling back to the environment, and Settings → Security labels the memory token's source.

## Set in the Web UI

| Where | What |
| --- | --- |
| Settings → **Sandbox** | Sandbox provider rows (E2B, Luxor, Runta, GMI Cloud, InstaBox, Tensorlake, Daytona, Sandcovery, KookaBox, a self-hosted E2B, or a local **Docker** daemon): API key plus whatever that runtime needs (endpoint, template/image, default machine size), and which row is the default. GMI needs a **template** — it has no base-image launch — and its machine size comes from that template. Sandcovery takes its provider, routing preference and machine size from its **slug** (default `sandcovery/2x4`). Docker needs no credential. |
| Settings → **Sandbox** → *Sandbox lifecycle & size* | Sandbox lifetime, pause-after-idle, kill-paused-after, default vCPU / RAM (the size applies only to providers that can size a sandbox per thread — Luxor, Runta, InstaBox, Tensorlake, Daytona, KookaBox and Docker; an E2B or GMI sandbox takes its size from its template's build, and a Sandcovery sandbox from its slug) |
| Settings → **Model providers** | Any OpenAI-compatible endpoint (OpenRouter, a gateway, a local vLLM) or a native Anthropic/Gemini provider: api type, base URL, key, models with context/output limits and reasoning effort, which one is the global default |
| Settings → **Projects** | Per repository: repo URL, default branch, sandbox provider, template, model provider, machine size (sizing providers only), shared env/secrets, sidebar colour |
| Settings → **Skills** / **MCP servers** | File-backed skills and remote MCP servers |
| Settings → **Telegram** | Channel bot token and the allowlist of user ids |
| Settings → **Notifications** | The separate "thread finished" bot token and chat ids |
| Settings → **Memory & persona** | MEMORY.md / SOUL.md / IDENTITY.md and facts |
| Settings → **Security** | The memory API token (HMAC), the public / Memory API URLs (with a **Check callback** preflight), and this browser's Web API token |
| Settings → **GitHub** | "Connect GitHub" (GitHub App OAuth), repository picker |

## Environment reference

### Required for a working install

Nothing. A container or a checkout starts and serves the Web UI with no variables at all; every
missing credential is one you can add in the UI afterwards. The variables below exist because most
deployments prefer to inject them.

| Variable | Default | Meaning |
| --- | --- | --- |
| `E2B_API_KEY` | empty | E2B API key. Used as the environment-derived E2B provider when no sandbox provider row is the default. |
| `LUXOR_API_KEY` / `RUNTA_API_KEY` / `GMI_SANDBOX_API_KEY` / `INSTABOX_API_KEY` / `TENSORLAKE_API_KEY` / `DAYTONA_API_KEY` / `KOOKABOX_API_KEY` | empty | Same fallback for a Luxor / Runta / GMI / InstaBox / Tensorlake / Daytona / KookaBox provider row whose key field is left empty (unattended installs). `TENKI_API_KEY` (the provider's former name) is still read when `LUXOR_API_KEY` is unset. `GMI_SANDBOX_API_KEY` is also the variable the GMI SDK itself reads. |
| `OR_KEY` | empty | LLM key, used when no model provider row is the global default. |
| `OR_URL` | empty | LLM base URL, e.g. `https://openrouter.ai/api/v1`. A bare host, an API root and a full `/chat/completions` URL all work. |
| `OR_MODEL` | `gpt-5.5` | Model name, e.g. `openai/gpt-4o`, `anthropic/claude-sonnet-4`. |

### Control plane

| Variable | Default | Meaning |
| --- | --- | --- |
| `ANKACLOUD_HOST` | `127.0.0.1` (`0.0.0.0` in the image) | Listen address |
| `ANKACLOUD_PORT` | `8000` | Listen port |
| `ANKACLOUD_DB` | `./ankacloud.db` (`/data/ankacloud.db` in the image) | SQLite file |
| `ANKACLOUD_CONFIG_DIR` | `~/.config/ankaloop` | Memory / skills / persona — the single source of truth pushed into every sandbox |
| `ANKACLOUD_WEB_TOKEN` | empty | Bearer token for `/api/*` and `/portal/*`. Empty = open API, acceptable only on localhost or behind tailnet auth. The live stream, portal pages and GitHub OAuth pass it as `?t=`; see [deployment](deployment.md#security-notes). |
| `ANKACLOUD_INSTANCE_ID` | empty | Stable id this control plane tags its sandboxes with. The reconciler's orphan sweep only terminates sandboxes carrying this id, so another control plane sharing a provider account (or a temporary instance) never deletes another's sandboxes. Empty = a UUID generated once and stored in SQLite (survives restarts). Set only to adopt an existing identity; legacy untagged sandboxes are not swept automatically. |
| `ANKACLOUD_LOG_LEVEL` | `INFO` | Log level for ankacloud's own loggers. The HTTP client loggers (`httpx`, `httpx2`, `httpcore`) stay at `WARNING` so request URLs that embed credentials (such as the Telegram bot token) are never logged. |

### Per-turn budgets and liveness

These widen ankaloop's defaults so a long task is not cut off mid-way. They have no UI.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_BASH_TOOL_LIMIT` | `500` | bash calls per turn; ankaloop's own default (100) forces a final answer too early. `0` = unlimited. |
| `SANDBOX_LLM_REQUEST_TIMEOUT_SECONDS` | `600` | LLM request timeout inside the sandbox |
| `SANDBOX_LLM_MAX_RETRIES` | `8` | Retries for transient LLM errors |
| `SANDBOX_LLM_RETRY_BASE_DELAY_SECONDS` | `2.0` | Exponential-backoff base |
| `TURN_STALL_SECONDS` | `3600` | A turn whose event stream is silent this long is treated as stalled and finalized through the dropped-stream path. `0` disables the watchdog. |
| `TURN_STALL_RECOVER_SECONDS` | `600` | After a stall, how long the real outcome is polled before it is recorded as `turn.error` |
| `SANDBOX_SETUP_TIMEOUT_SECONDS` | `900` | Timeout for `.agents/setup` in a fresh sandbox |
| `DREAM_INTERVAL_MINUTES` | `360` | Memory consolidation interval; `0` disables the dreamer (archiving then triggers nothing either) |
| `ANKACLOUD_SKILLS_DEFAULT_BIND_MAX` | `20` | Up to this many skills, an unbound thread mounts all of them; above it, only explicitly bound ones. `0` disables default binding. |

### Memory API

| Variable | Default | Meaning |
| --- | --- | --- |
| `ANKACLOUD_MEMORY_TOKEN` | empty | HMAC key for per-thread memory tokens. Empty = the memory API is off and each sandbox keeps ankaloop's local memory. |
| `ANKACLOUD_PUBLIC_URL` | empty | How sandboxes reach this control plane (memory callback, OAuth callback, commit trailers) |
| `ANKACLOUD_MEMORY_PUBLIC_URL` | empty | Separately exposed memory API, when the UI lives on a private network |

A sandbox receives only `HMAC(token, thread_id)`: it can read its own thread's notes, the global
MEMORY.md/facts and the persona (read-only), and write only into its own namespace. It cannot read
the event log of other threads, and the token stops working once the thread is archived.

`GET /api/memory/health` is an unauthenticated reachability probe (no data and no token
required); every thread path still answers `401` without a valid bearer token. Settings →
Security → **Check callback** (`POST /api/settings/memory/check`) checks both from the control
plane and returns a sanitized error when the callback URL is not reachable or its query string
carries credentials.

### Telegram

| Variable | Default | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | empty | Channel bot; without it the channel does not start |
| `TELEGRAM_ALLOWED_USER_IDS` | empty | Comma-separated ids allowed to talk to the bot; empty serves nobody |
| `TELEGRAM_STREAM_INTERVAL_SECONDS` | `1.5` | Minimum interval between edits of a streaming reply |
| `TELEGRAM_STREAM_MIN_CHARS` | `40` | New characters needed to trigger an edit |
| `NOTIFY_TELEGRAM_BOT_TOKEN` | empty | Bot for "thread finished" pushes, deliberately separate from the channel bot |
| `NOTIFY_TELEGRAM_CHAT_IDS` | empty | Recipients of those pushes (a user id, or a negative id for a group) |
| `NOTIFY_TELEGRAM_API_BASE` | `https://api.telegram.org` | Self-hosted Bot API server |

### GitHub

The preferred credential is a GitHub App user token: commits are attributed to you and the token
refreshes automatically. A PAT works as a fallback.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GITHUB_APP_CLIENT_ID` / `GITHUB_APP_CLIENT_SECRET` | empty | OAuth client of the App; setting both enables "Connect GitHub" |
| `GITHUB_APP_ID` | empty | Optional: lets Projects → "From GitHub" list repositories without OAuth (signed App JWT) |
| `GITHUB_APP_PRIVATE_KEY_FILE` | empty | Path to the App's `.pem` (recommended; a systemd `EnvironmentFile` cannot hold newlines) |
| `GITHUB_APP_PRIVATE_KEY` | empty | The PEM inline, newlines written as literal `\n` |
| `GITHUB_APP_SLUG` | empty | Used to build the "grant more repositories" link |
| `GITHUB_TOKEN` | empty | PAT fallback (Contents / Pull requests read-write) |
| `GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL` | empty | Commit identity; empty uses the credential's GitHub profile |

The real GitHub token never enters the sandbox: it is injected by the E2B egress proxy for hosts
that need it.

### E2B specifics

Only needed when you are not configuring E2B as a provider row in the UI.

| Variable | Default | Meaning |
| --- | --- | --- |
| `E2B_DOMAIN` | empty | Self-hosted E2B domain (empty = E2B cloud) |
| `E2B_TEMPLATE` | empty | Template name; its build fixes the machine size (`deploy/template/build.py`) |
| `E2B_USE_CUSTOM_TEMPLATE` | `0` | `1` only when the template's start command already runs `anka serve`. Note that a start command does not receive the sandbox envs (including its `ANKA_API_KEY`), so such a server comes up unauthenticated — prefer `0`. |

### Self-hosted E2B: control plane in one sandbox, agents in another

When the control plane itself runs in a sandbox and creates agent sandboxes on the same or
another provider, provider pings and agent creation can work while memory writes still fail: the
agent has to reach the control plane's memory callback over a public URL.

1. **Use a custom E2B provider for a self-hosted endpoint.** Save a provider based on E2B with the
   custom/unverified option (API `{"kind": "e2b", "custom": true, ...}`, stored as `custom:e2b`).
   A verified `e2b` provider intentionally pins the official endpoint: its domain is read-only
   and a saved replacement is ignored. Only `custom:e2b` stores and uses `domain` for a
   self-hosted E2B.
2. **Make the control-plane port publicly reachable.** Listen on `ANKACLOUD_HOST=0.0.0.0` and
   publish the port through the provider. Preview proxies may require their own traffic token;
   for an E2B-style provider that is the sandbox create option
   `network={"allow_public_traffic": True}` (the legacy `secure=False` option does not disable
   preview traffic tokens). Public reachability and application authentication are separate
   layers: allowing public traffic only lets a request reach the control plane, where the memory
   API still requires its bearer token.
3. **Set the memory callback URL explicitly.** In Settings → Security → Memory API set the HMAC
   token and **Memory API URL** (or set `ANKACLOUD_MEMORY_PUBLIC_URL`) to the public
   control-plane URL, e.g. `https://<control-plane-port>-<sandbox-id>.provider.example`. It wins
   over `ANKACLOUD_PUBLIC_URL`, which may be a private UI address. Never embed a provider traffic
   token or the memory token in the URL: sandboxes send only the per-thread
   `Authorization: Bearer HMAC(token, thread_id)` header, and the memory client has no custom
   header option, so the callback URL itself must be credential-free.
4. **Run the settings preflight.** Settings → Security → **Check callback**
   (`POST /api/settings/memory/check`) makes two credential-free requests from the control plane:
   `GET /api/memory/health` must answer `200 {"ok": true}`, and an unauthenticated thread path
   (`GET /api/memory/threads/preflight/v1/stats`) must answer `401`. The check takes the form's
   current (possibly unsaved) public URL, Memory API URL and token presence, so it can be run
   before saving; it refuses loopback/unspecified hosts (this control plane testing itself is not
   reachable from another sandbox) and reports only status codes, without response bodies. URLs
   carrying userinfo or a query string/fragment are rejected both by the preflight and by the
   settings save, so tokens are never embedded in a URL or echoed in an error. Run it before
   creating threads; a `403` means the preview port still requires a provider traffic token, and
   a connection error means the port is not published or the URL is wrong.
5. **Check from an agent sandbox without credentials.** If the control plane cannot reach its own
   public URL (NAT hairpin) or you want to confirm the sandbox's view, run this inside another
   sandbox on the same provider:

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' \
     "$ANKACLOUD_MEMORY_PUBLIC_URL/api/memory/health"                      # expect 200
   curl -sS -o /dev/null -w '%{http_code}\n' \
     "$ANKACLOUD_MEMORY_PUBLIC_URL/api/memory/threads/preflight/v1/stats" # expect 401
   ```

   `200` on the health path proves public reachability; `401` on the thread path proves the
   application's memory authentication is in front of it.

See [deployment](deployment.md#making-it-reachable) for the general reachability options.

### InstaBox specifics

An InstaBox machine is a Firecracker microVM; its provider row holds the API key, an optional
template and the default machine size. The account plan enforces limits before the control plane
can create a sandbox:

- **Free plan: 1 machine total, 1 running at once, 4 vCPU / 8 GiB only.** A suspended (paused)
  machine still counts toward the 1-machine limit, so a second thread fails at sandbox creation
  with HTTP `429 quota_exceeded` — `sandbox limit reached (1 of 1)` — which InstaBox marks
  `retryable: false`. Archive/delete the existing thread (or upgrade the plan) before starting
  another thread on that account.
- The orphan sweep only deletes machines whose name starts with `ankacloud-`, the prefix the
  adapter gives every machine it creates; your own InstaBox machines in the same account are left
  alone.
- The provider's **Test** button reports the machine count from `GET /v1/usage`. When a thread
  fails while starting its sandbox, check the InstaBox side first:
  `curl -H "X-API-Key: $INSTABOX_API_KEY" https://api.instabox.sh/v1/usage` for the limits and
  machine count, and `GET /v1/machines` for each machine's state (`running`, `suspended`,
  `stopped`). Delete stale machines with `instabox rm <id>` (or `DELETE /v1/machines/<id>` with
  `X-Confirm-Delete: <id>`), then retry the thread.
- Paid plans raise the limits (for example Pro allows 500 machines, 100 running at once); the
  provider still sets a one-day `deleteAfterSeconds` backstop on each machine. Idle threads are
  parked (or killed) by the reconciler, but archiving a finished thread is what frees its
  machine slot.

### Sandcovery specifics

Sandcovery is one API over many sandbox providers. Its provider row holds the API key, the API
endpoint (`https://www.sandcovery.com`) and a **slug** such as `sandcovery/2x4` (the default),
`sandcovery/2x4:fastest`, `sandcovery/2x4:most-reliable` or a single provider like `ec2/2x4`.
`sandcovery/<size>` slugs ask Sandcovery to rank the providers that offer that size (price by
default) and fall back to the next one when a create fails; the slug fixes the machine size, so a
project's vCPU / RAM fields do not apply. An optional **Image** setting maps to the API's OCI
`image` (empty uses the routed provider's default).

- Commands, files, ports, pause/resume and TTL extension all go through the same API, but what a
  routed provider supports varies (`GET /api/v1/providers/{name}` lists its features). During
  verification `sandcovery/2x4` and `:most-reliable` picked runcloud (pause, ports and extend),
  while `:fastest` fell back to modal (ports, but no pause or extend). A provider that cannot pause
  answers `422 unsupported`; one that cannot extend is logged and the sandbox keeps its current
  TTL.
- The adapter creates `/home/user` (the agent layout's home, owned by the login user even when
  the provider runs unprivileged), pins `HOME` / `XDG_CONFIG_HOME` there, and installs `git` and
  `curl` with apt in the bootstrap when the routed image lacks them. `anka serve` is installed
  with `uv` at create time, like the other non-template providers.
- Port previews are private: the adapter returns the port's host
  (`https://<sandbox-id>-<port>.sandcovery.app`, derived from the sandbox id) and sends the
  port's `machine_token` in the `X-Sandcovery-Preview-Token` header for the agent and `/portal/`.
  Some routed preview proxies (InstaBox) drop the `Authorization` header, so agent calls also
  carry the sandbox key in `X-API-Key` (anka serve accepts both). The stable host and token remain
  valid until the sandbox is deleted or the API key is revoked.
- A sandbox ends at its TTL (60–86400 s, counted from create, paused time normally stops the
  clock). The reconciler extends a running turn with `POST /extend`; a provider that caps the TTL
  lower answers `422 unsupported`, which the adapter logs and leaves to the current expiry. A
  provider can also cap a foreground command (InstaBox: 600 s); the `422` names its limit and the
  adapter retries once with that timeout.
- The orphan sweep only deletes sandboxes named `ankacloud-<instance>-*`, where the instance
  segment is derived from this control plane's instance id; your own Sandcovery boxes, another
  control plane's sandboxes, and legacy untagged ones in the same organization are left alone.
- The provider's **Test** button lists `GET /api/v1/sandboxes`. To inspect from outside:
  `curl -H "Authorization: Bearer $SANDCOVERY_API_KEY" https://www.sandcovery.com/api/v1/sandboxes`.

### KookaBox specifics

A KookaBox provider row holds the API key (made at `https://app.kookabox.dev/keys`), an optional
image, the kind of box and the default size. Full Linux, the default kind, has `sudo`, `apt` and
Docker; Light starts faster and has no `sudo`.

- The default size is 1 vCPU, 1 GB of memory and 2 GB of disk. A paused box does not count as
  running, but keeps its disk. When the account is at its [limits](https://docs.kookabox.dev/good-to-know/limits),
  creation fails with `403 account_limit`: archive a thread to free its box.
- The API limits calls per minute. The adapter waits and tries again when it is over.
- The orphan sweep only deletes boxes named `ankacloud-*` that carry this control plane's instance
  id; other boxes in the account are left alone.
- The provider's **Test** button lists `GET /v1/boxes`. To inspect from outside:
  `curl -H "Authorization: Bearer $KOOKABOX_API_KEY" https://api.kookabox.dev/v1/boxes`.

### Tensorlake specifics

A Tensorlake sandbox is a cloud-hypervisor microVM; its provider row holds the API key, an optional
image name (`tensorlake/ubuntu-systemd`, `tensorlake/debian-minimal`, or a registered image; empty
uses the platform default, `tensorlake/ubuntu-minimal` today) and the default machine size. The
adapter creates every sandbox as a **named** one so it can suspend and resume; the agent port 8080
is exposed through Tensorlake's public user-port URL
(`https://8080-<sandbox-id>.sandbox.tensorlake.ai`), and `anka serve` still requires its own
`ANKA_API_KEY`. The unauthenticated-access flag Tensorlake needs for that port is sandbox-wide, so
any other port exposed through `/portal/` is reachable without credentials at the same kind of URL
(management stays protected by the Tensorlake API key).

- **Free plan: 1 running sandbox, 1 vCPU / 1 GB / 10 GiB, idle timeout up to 2 hours.** A
  suspended sandbox does not count toward the running limit; a second concurrently running
  sandbox fails at create with HTTP `400` (`... reached its quota`). Use a paid plan for larger
  sizes or more concurrent threads.
- `timeout_secs` is an idle threshold, not a wall-clock lifetime: a named sandbox suspends when no
  proxied traffic has been in flight for that long and resumes on the next request. The reconciler
  renews it with a proxied call while a turn runs.
- The orphan sweep only deletes sandboxes whose name starts with `ankacloud-`; your own
  `tl sbx create` sandboxes in the same project are left alone.
- The provider's **Test** button reports the active sandbox count from `GET /sandboxes`. To inspect
  an account from outside: `curl -H "Authorization: Bearer $TENSORLAKE_API_KEY"
  https://api.tensorlake.ai/sandboxes`. Delete stale sandboxes with
  `DELETE https://api.tensorlake.ai/sandboxes/<id>` (same auth).

### Daytona specifics

A Daytona sandbox is a microVM created from a platform image (`daytona-base` by default, or an
image name / `img_...` id set on the project or provider row); the provider row holds the API key
(`dtn_...`), the optional image and the default machine size. Sandboxes are created **persistent**
so pause/resume works — files, memory and running processes survive a pause. The API sizes a
sandbox in CPU cores (`1 core = 2 vCPU`) and MiB; the adapter converts the project's vCPU count
and applies both the reserved and maximum fields so the sandbox runs at exactly that size.

- The sandbox runs as `root` with home `/root`; the adapter creates `/home/user` and pins
  `HOME=/home/user` / `XDG_CONFIG_HOME=/home/user/.config` for every command and for `anka serve`
  (the default image ships git, curl and python3; ankaloop is installed with uv at first start).
- Commands run through the sandbox's toolbox proxy (`POST .../processes`); files use
  `.../files/upload` and `.../files/download` on the same proxy. The API key authenticates both.
- The lifetime is a wall-clock timeout with `on_timeout=pause` (Daytona's persistent Linux default
  is 300 s; the adapter sets the control plane's `sandbox_timeout_seconds`). While a turn runs the
  reconciler patches the lifecycle policy to restart the countdown. Idle threads are parked by the
  reconciler, and a paused sandbox is resumed on the next message (and by incoming traffic, since
  `wake_on_request` is on).
- Port 8080 is published with `PUT /sandboxes/{id}/ports/8080 {"public": true}` and the returned
  `https://<port>-<uuid>.<domain>/` URL stays the same across pause/resume. It is reachable without
  a credential (like Tensorlake's user ports), while `anka serve` still requires its `ANKA_API_KEY`
  (the preview proxy drops `Authorization`, so the adapter also sends the key as `X-API-Key`);
  ports exposed through `/portal/` are public too.
- The orphan sweep only deletes `ankacloud-*` sandboxes carrying the `ankacloud=1` label and this
  control plane's instance id (`ankacloud_instance`), so your own sandboxes and another control
  plane's sandboxes in the same account are left alone. The provider's **Test**
  button reports the sandbox count from `GET /sandboxes/search`. To inspect from outside:
  `curl -H "Authorization: Bearer $DAYTONA_API_KEY"
  "https://api.daytona.com/sandboxes/search?limit=100"`; delete a stale sandbox with
  `curl -X DELETE -H "Authorization: Bearer $DAYTONA_API_KEY"
  https://api.daytona.com/sandboxes/<id>`.

### Local Docker specifics

The Docker provider runs each thread in a container on a local Docker daemon: an image, a network,
and nothing to authenticate with. It is the zero-account way to try ankacloud, and it is **not** an
isolation boundary — containers share this machine's kernel, and the daemon it talks to is root
there. Use E2B, Luxor, Runta, GMI Cloud, InstaBox, Tensorlake, Daytona, Sandcovery or KookaBox when the code being run is untrusted.

| Setting (Settings → Sandbox) | Default | Meaning |
| --- | --- | --- |
| Image | `ghcr.io/tao12345666333/ankacloud-sandbox:1` | Agent image. `docker compose` at the repository root builds it; any image with `anka` or `uv` also works (one with neither gets ankaloop installed on first start). |
| Docker network | empty | Network sandbox containers join. Empty uses the control plane's own network when it runs in a container, else Docker's `bridge`. |

- **Control plane in a container** (the root `docker-compose.yml`): sandboxes join the control
  plane's network and reach the Memory API and `anka serve` over container IPs. Nothing is
  published to the host and no public URL is needed.
- **Control plane on the host**: the agent port is published on `127.0.0.1`, and sandboxes reach the
  host as `host.docker.internal` (the container gets an explicit `host-gateway` entry). The process
  needs access to the Docker socket — add your user to the `docker` group, otherwise every create
  fails with `permission denied ... /var/run/docker.sock`. A loopback-only control plane
  (`ANKACLOUD_HOST=127.0.0.1`, the default) cannot be reached that way: run it with
  `ANKACLOUD_HOST=0.0.0.0`, or set `ANKACLOUD_MEMORY_PUBLIC_URL` to an address the sandboxes can
  reach.
- A container has no expiry, so `SANDBOX_TIMEOUT_SECONDS` does not apply. Idle sandboxes pause
  (their processes are frozen and resume in place) and paused ones are removed after
  `PAUSED_KILL_HOURS`.
- Only the agent port is mapped. The `/portal/` preview proxy reports that this provider cannot
  publish another port.

## LLM variable fallbacks

`OR_*` is the control plane's shorthand; these are the ankaloop names it maps to, and they apply
only when the corresponding `OR_*` value is empty. Most deployments never set them.

| Variable | Falls back from |
| --- | --- |
| `OPENAI_API_KEY` | `OR_KEY` |
| `ANKA_OPENAI_BASE` | `OR_URL` |
| `ANKA_CHAT_MODEL` | `OR_MODEL` |
| `ANKA_API_TYPE` | provider's api type (default `openai`) |
| `ANKA_REASONING_EFFORT` | provider's effort (default `high`) |
