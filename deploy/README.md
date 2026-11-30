# Bare-metal deployment (systemd)

A single-process FastAPI control plane with SQLite, and no external dependencies such as a database
or a message queue; sandboxes run in a cloud sandbox provider (E2B by default), so the machine only
needs a Python environment and network access. Running `ankacloud` from a venv under systemd is
therefore enough — no Docker required.

Prefer containers? Every release also ships `ghcr.io/tao12345666333/ankacloud`; see
[Run with Docker](../docs/deployment.md#docker) and [docker-compose.yml](docker-compose.yml).

## Directory layout

```
/opt/ankacloud          git checkout + .venv (created by uv sync; the service only reads it)
/etc/ankacloud/env      environment file (0600, owned by root); optional — credentials can be
                        added in the Web UI instead
/var/lib/ankacloud      service user's home: SQLite db + ~/.config/ankaloop memory
/etc/systemd/system/ankacloud.service
```

## Prerequisites

- Linux with systemd, and root (sudo)
- git and curl; the uv installer is fetched automatically (uv installs Python 3.12 and the
  dependencies, so the machine does not need Python preinstalled)
- Outbound network: PyPI (to install dependencies) + E2B API + OpenRouter (or your own LLM endpoint)

## One-command install

```bash
sudo ./deploy/install.sh                       # clones into /opt/ankacloud by default
# or point it at a repository/path:
sudo INSTALL_DIR=/srv/ankacloud ./deploy/install.sh git@github.com:tao12345666333/ankacloud.git
```

The script creates the `ankacloud` system user, clones the code, installs the venv with
`uv sync --frozen --no-dev`, generates `/etc/ankacloud/env` from [env.example](env.example),
renders [ankacloud.service](ankacloud.service) and enables it (without starting it).

After installing:

```bash
sudo nano /etc/ankacloud/env     # optional: E2B_API_KEY / OR_* / ANKACLOUD_WEB_TOKEN
sudo systemctl enable --now ankacloud
curl http://127.0.0.1:8000/api/health   # {"ok": true}
```

With the env file left empty the control plane still starts and serves the Web UI; add a sandbox
provider and a model provider in **Settings** to make threads run. `ANKACLOUD_WEB_TOKEN` is
recommended as soon as the service is reachable from anywhere but localhost — see
[security notes](../docs/deployment.md#security-notes).

## Routine updates

```bash
sudo ./deploy/update.sh          # pull origin/main, uv sync, restart, health check
sudo ./deploy/update.sh some-branch
```

The health check requests `/api/health` and automatically sends `ANKACLOUD_WEB_TOKEN` from
`/etc/ankacloud/env` (once a token is set, that endpoint sits behind the auth middleware too and a
bare curl gets a 401). If the check does not pass within 30 seconds the script rolls back to the
previous commit and restarts; if that still fails, look at the logs:

```bash
journalctl -u ankacloud -n 100 --no-pager
```

## Automated deploys

Publishing a release deploys it to this host automatically: `.github/workflows/deploy.yml` runs the
test suite on a GitHub-hosted runner and then calls `update.sh <tag>` on the self-hosted runner
(`runs-on: [self-hosted, deploy]`), attached to the `production` environment so each deploy shows
up under the repository's Deployments. The runner user's only sudo allowance is that one
`update.sh` call, and the repository is public, so no deploy credentials are needed. Merely
pushing a tag runs tests (ci.yml) but deploys nothing; prereleases are not deployed.

## Public exposure (optional)

The default listen address is `127.0.0.1:8000`, reachable only from the machine itself. Pick one of
the two ways to expose it.

### Option A: tailscale serve (recommended for single-user setups)

If the machine is already on your tailnet, one command does it, with TLS included:

```bash
tailscale serve --bg 8000    # persists across restarts; reachable inside the tailnet at https://<host>.<tailnet>.ts.net
# If you need public reachability (e.g. a phone outside the tailnet):
tailscale funnel --bg 8000   # requires funnel to be allowed in the tailnet policy first
```

SSE streaming events work fine behind tailscale serve/funnel (it is an unbuffered streaming reverse
proxy, and the app also sends a keepalive every 15 seconds). Do not configure a path rewrite — pass
paths through unchanged.

**When using tailscale serve, prefer leaving `ANKACLOUD_WEB_TOKEN` empty**: the tailnet itself is the
authentication boundary. The reason is in the known issue below.

### Option B: nginx + TLS

For a real domain or a public service, use [nginx.conf.example](nginx.conf.example). Note that SSE
streaming events require `proxy_buffering off` plus a long read timeout; the template already has
both.

### Known issue: the token conflicts with the Web UI's live stream

Once `ANKACLOUD_WEB_TOKEN` is set, every `/api/*` endpoint (except `/api/memory`) requires a bearer
token — but the frontend's live event stream uses the browser's native `EventSource`, which
**cannot send an Authorization header**, so it gets a 401: history still loads, live updates do not
arrive. Therefore:

- Inside a tailnet (serve, recommended): leave the token empty and rely on tailnet auth; everything
  works.
- Publicly exposed (funnel or nginx): with a token and the current frontend the live stream is
  broken; the stream endpoint needs query-parameter token support or the frontend needs to switch
  to fetch-based streaming. Update this section once that is fixed.

### Machine-local use only

An SSH port forward (`ssh -L 8000:127.0.0.1:8000 <host>`) also works and requires nothing installed.

## Security notes

- Web API auth: with `ANKACLOUD_WEB_TOKEN` set, `/api/*` (except memory) requires
  `Authorization: Bearer <token>`; leaving it empty disables auth, so pair that with listening on
  127.0.0.1 only or with protection at the reverse-proxy layer.
- `/etc/ankacloud/env` holds API keys, is mode 0600 and readable by root only; systemd runs as the
  `ankacloud` user, the venv is read-only, and only `/var/lib/ankacloud` is writable (see the unit's
  hardening options).

## Common operational commands

```bash
systemctl status ankacloud
systemctl restart ankacloud          # restart is required after changing env
journalctl -u ankacloud -f
sqlite3 /var/lib/ankacloud/ankacloud.db   # threads/events data
```

## Backup

There are only two stateful things, so packing `/var/lib/ankacloud` is enough (for `ankacloud.db`,
prefer `sqlite3 ... '.backup'` or stop the service before copying):

- `ankacloud.db` — thread history and the event stream
- `.config/ankaloop/` — memory / skills / config (the single source of truth)

The sandbox itself does not matter: it is an E2B cloud resource, recreated automatically if lost,
and the session snapshot is backed up to the control plane after every turn.

## Migrating to another machine

```bash
# old machine
tar czf ankacloud-data.tgz -C /var/lib ankacloud
# on the new machine, after installing
tar xzf ankacloud-data.tgz -C /var/lib
chown -R ankacloud:ankacloud /var/lib/ankacloud
```
