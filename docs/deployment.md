# Deployment

The control plane is a **long-running process**: the reconciler has to tick steadily and the Web
API and memory API must stay reachable. It needs no database server, no queue and no other
service — one SQLite file plus one config directory is the whole state.

Requirements:

- **Reachability** — the Web UI from wherever you browse, and (if you use shared memory or
  Telegram) the memory API from the sandbox cloud.
- **A persistent volume** for the SQLite file and the memory/config directory.
- **A sandbox provider** — E2B by default, or Luxor / Runta / GMI Cloud / InstaBox / Tensorlake / Daytona / Sandcovery / KookaBox / a self-hosted E2B.
- **An LLM endpoint** — OpenRouter, a gateway, or any OpenAI-compatible server.

Both are added in the Web UI **Settings** after the first start, so a container needs no secret at
boot. Injecting them as environment variables is optional and only useful for unattended installs;
see [configuration](configuration.md).

## Docker

Every release publishes a multi-arch (amd64/arm64) image to
[`ghcr.io/tao12345666333/ankacloud`](https://github.com/tao12345666333/ankacloud/pkgs/container/ankacloud)
with tags `1.2.3`, `1.2`, `1`, `latest`.

```bash
docker run -d --name ankacloud --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v ankacloud-data:/data \
  ghcr.io/tao12345666333/ankacloud:1

curl http://127.0.0.1:8000/api/health    # {"ok": true, "version": "1.3.1"}
```

Open <http://127.0.0.1:8000> and add a sandbox provider and a model provider in Settings.
Credentials can equally be injected at run time:

```bash
docker run -d --name ankacloud --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v ankacloud-data:/data \
  -e E2B_API_KEY=e2b_... \
  -e OR_URL=https://openrouter.ai/api/v1 -e OR_KEY=sk-or-... -e OR_MODEL=anthropic/claude-sonnet-4 \
  -e ANKACLOUD_WEB_TOKEN="$(openssl rand -hex 24)" \
  ghcr.io/tao12345666333/ankacloud:1
```

Or with compose, if you prefer a file over flags:

```bash
cp deploy/env.example deploy/.env && $EDITOR deploy/.env
docker compose -f deploy/docker-compose.yml up -d
```

Inside the container ankacloud listens on `0.0.0.0:8000`, keeps `ankacloud.db` and
`.config/ankaloop` under `/data`, and runs as an unprivileged user (uid 10001). To build it
yourself: `docker build -t ankacloud .`

Upgrade with `docker compose pull && docker compose up -d`; back up the `ankacloud-data` volume.

### Everything local: the Docker sandbox stack

The repository's root `docker-compose.yml` also runs the **Docker sandbox provider**: it mounts the
Docker socket so the control plane can create one container per thread, builds the agent image
(`deploy/docker/Dockerfile`), and points sandboxes at `http://ankacloud:8000` for memory. No cloud
sandbox account and no public URL are needed.

```bash
docker compose up --build      # builds both images, starts the control plane on 127.0.0.1:8000
```

In Settings → Sandbox add a provider of kind **Local Docker** and make it the default. The
mounted socket is root on this host, so this stack is for local development and single-user
self-hosting, not for untrusted code. The `sandbox-image` service exists only to build the image;
it runs `true` and exits. Sandbox containers carry the label `ankacloud.sandbox`, stop when their
thread is archived, and `docker ps --filter label=ankacloud.sandbox` lists any that remain.


## Bare metal (systemd)

[`deploy/README.md`](../deploy/README.md) is the full guide. In short:

```bash
sudo ./deploy/install.sh                       # clones into /opt/ankacloud
sudo nano /etc/ankacloud/env                   # optional: E2B_API_KEY, OR_*, ANKACLOUD_WEB_TOKEN
sudo systemctl enable --now ankacloud
curl http://127.0.0.1:8000/api/health          # {"ok": true}
```

Layout: `/opt/ankacloud` (checkout + venv), `/etc/ankacloud/env` (0600, root), `/var/lib/ankacloud`
(SQLite + memory), `/etc/systemd/system/ankacloud.service`.

To update: `sudo ./deploy/update.sh` — pulls `origin/main`, runs `uv sync`, restarts, health-checks
and rolls back automatically on failure.

## Making it reachable

The default listen address is `127.0.0.1:8000`. Pick one:

- **tailscale serve** (recommended for single-user setups): `tailscale serve --bg 8000` — TLS
  included, tailnet as the authentication boundary. `tailscale funnel --bg 8000` additionally
  exposes it publicly.
- **nginx + TLS**: use [`deploy/nginx.conf.example`](../deploy/nginx.conf.example). SSE streaming
  needs `proxy_buffering off` and a long read timeout; the template has both.
- **SSH port forward**: `ssh -L 8000:127.0.0.1:8000 <host>`, nothing to install.

Set `ANKACLOUD_PUBLIC_URL` (Settings → Security, or the environment) to the public address once you
have one: sandboxes use it for the memory callback, and GitHub OAuth and commit trailers use it for
links. If only the memory API is public (UI on a tailnet, memory API behind a path-scoped tunnel),
set `ANKACLOUD_MEMORY_PUBLIC_URL` separately.

## Security notes

- **Web API auth**: with `ANKACLOUD_WEB_TOKEN` set, `/api/*` and `/portal/*` require
  `Authorization: Bearer <token>`. The live event stream (`EventSource`), portal pages and the GitHub
  "Connect" link cannot set that header, so every guarded path (including `/auth/github/start`) also
  accepts `?t=<token>`; the web UI appends it itself. Empty means an open API — acceptable only on
  localhost or behind tailnet auth.
- **Token in query strings**: those URLs carry the token as `?t=`, and query strings are logged. The
  control plane's own uvicorn access log (`journalctl -u ankacloud` under the systemd unit) records
  every stream open and reconnect, and a reverse proxy records them too. Restrict log access and
  redact the `t=` parameter before shipping logs off-host; a redacting access-log filter is a
  follow-up.
- **Credentials** live in `/etc/ankacloud/env` (0600) or in SQLite (provider keys are stored
  plaintext, same trust boundary as the database) and are always returned masked by the API.
- **Sandbox isolation**: code, shell and network all run inside the sandbox, never on the control
  plane. The real GitHub token is injected by the provider's egress proxy, not passed into the
  sandbox.
- **Memory API**: each sandbox only holds `HMAC(token, thread_id)` and only reaches its own
  thread's scope. `GET /api/memory/health` is a credential-free reachability probe; Settings →
  Security → **Check callback** tests the callback's health and auth paths without sending
  secrets. For a control plane running in one sandbox with agents in another, see the
  [self-hosted E2B recipe](configuration.md#self-hosted-e2b-control-plane-in-one-sandbox-agents-in-another).

## Backup and migration

Two stateful things:

- `ankacloud.db` — threads, events, settings, providers
- `.config/ankaloop/` — memory, skills, persona

Sandboxes are disposable: they are recreated on demand and the session is backed up to the control
plane after every turn.

```bash
# bare metal
sqlite3 /var/lib/ankacloud/ankacloud.db ".backup /tmp/ankacloud.db"
tar czf ankacloud-data.tgz -C /var/lib ankacloud

# docker
docker run --rm -v ankacloud-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/ankacloud-data.tgz -C /data .
```

To migrate, install on the new machine and unpack over the data directory, then
`chown -R ankacloud:ankacloud /var/lib/ankacloud` (bare metal).

## GitHub App (optional)

The agent pushes and opens PRs inside the sandbox with a GitHub App **user token**, so commits
carry your identity and the token refreshes automatically. One-time setup:

1. **Create the App**: GitHub → Settings → Developer settings →
   [GitHub Apps](https://github.com/settings/apps) → New GitHub App.
   - **Callback URL**: `${ANKACLOUD_PUBLIC_URL}/auth/github/callback` — it must match the control
     plane's public URL, or the OAuth round trip fails.
   - Tick **Request user authorization (OAuth) during installation** and **Expire user
     authorization tokens**; no webhook.
   - Permissions: Contents / Pull requests / Issues / Workflows = Read & write, Metadata = Read.
   - "Where can this app be installed": Only on this account.
   - Note the **App ID** and the **Client ID**.
2. **Generate a private key**: App settings → Private keys → Generate, then put the `.pem` on the
   control-plane machine (`/etc/ankacloud/github-app.pem`, `chmod 600`) and **never commit it**.
3. **Configure it**:

   ```bash
   # Required: the OAuth user token (this is what shows "Connect GitHub")
   GITHUB_APP_CLIENT_ID=Iv1.xxxxxxxx
   GITHUB_APP_CLIENT_SECRET=xxxxxxxx
   # Optional: lets "⇩ From GitHub" list repositories without OAuth
   GITHUB_APP_ID=123456
   GITHUB_APP_PRIVATE_KEY_FILE=/etc/ankacloud/github-app.pem
   GITHUB_APP_SLUG=my-ankacloud
   ```

   `GITHUB_APP_PRIVATE_KEY` can hold the PEM directly (newlines as literal `\n`).
4. **Install and authorize**: App settings → Install App → pick your account → tick only the
   repositories the agent may touch → Install. Then click "Connect GitHub" in the Web UI sidebar;
   `GitHub: <your login>` means you are done.
5. **Add more repositories**: Projects → "⇩ From GitHub" → Grant more repositories → tick → Save →
   Refresh → select → Add selected (one project per repository).

Without an App, set `GITHUB_TOKEN` (a fine-grained PAT with Contents / Pull requests read-write).
The "⇩ From GitHub" repository list needs App credentials; a PAT alone cannot list repositories.