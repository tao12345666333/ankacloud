# AGENTS.md

ankacloud: a single-user "agent-in-sandbox" control plane (FastAPI + SQLite), where each thread maps to an ankaloop agent running `anka serve` in a cloud sandbox (E2B by default).

## Common commands

```bash
uv sync --frozen          # install dependencies (incl. dev group, from uv.lock)
uv run pytest -q          # run tests (all unit tests with fakes, no external services/secrets needed)
uv run uvicorn ankacloud.main:app --host 127.0.0.1 --port 8000
```

Python >= 3.11; tooling goes through uv only — do not install packages manually with pip; when changing dependencies, update `pyproject.toml` then run `uv lock`.

## Environment / configuration

- Almost everything is configured in the Web UI and stored in SQLite: sandbox providers, model providers, projects, skills, MCP servers, Telegram, notifications, the memory token (`ankacloud/settings.py`, `sandbox/settings.py`, `providers.py`). The environment is only the **fallback** for those, and the sole source for a few (listen address, DB path, `ANKACLOUD_WEB_TOKEN`, GitHub App credentials, per-turn budgets). `ankacloud/config.py` calls `load_dotenv()` to read `.env`; real environment variables take precedence over `.env`. See `docs/configuration.md`.
- Template: `deploy/env.example` (the deploy path `/var/lib/ankacloud` applies to bare-metal systemd deploys; use local paths such as `./ankacloud.db` and `~/.config/ankaloop` for local development).
- `.agents/setup` generates a local `.env` (empty secrets) when no sandbox provider key is set: empty secrets are enough to run the unit tests and start the Web UI, but actually creating sandboxes / calling LLMs requires a sandbox provider and a model provider — configured in the Web UI, or via `E2B_API_KEY` / `OR_KEY` / `OR_MODEL` in the environment.
- `ANKACLOUD_WEB_TOKEN` empty = Web API is unauthenticated (acceptable for local development only).

## Verification

- After changes, verify at least: `uv run pytest -q`, and once the service is up, `curl http://127.0.0.1:8000/api/health` returns `{"ok":true}`.
- Web UI changes: the frontend is `ankacloud/web/static/{index.html,app.css,app.js}` (no build step). Check desktop and phone layouts — phone breakpoint is `max-width: 900px`; touch targets, the off-canvas drawer (`inert` while closed) and dialogs (bottom sheet with sticky actions) are tuned for it.

## End-to-end checks with a real model

- Any OpenAI-compatible endpoint works through the same path: `OR_URL=... OR_KEY=... OR_MODEL=...` on a throwaway control plane (`ANKACLOUD_DB=/tmp/... ANKACLOUD_CONFIG_DIR=/tmp/... uvicorn ankacloud.main:app --port <spare>`), then `POST /api/threads` + `/messages` and read `/events`.
- To verify sandbox↔control-plane memory end to end, point `ANKACLOUD_MEMORY_PUBLIC_URL` (or `ANKACLOUD_PUBLIC_URL`) at a host reachable from sandboxes, or test the memory API directly with `Config.thread_memory_token(thread_id)`.

## Developing ankacloud inside an ankacloud sandbox

An agent dispatched to this repo by ankacloud (thread selected project "ankacloud"):

- The control plane creates a provisional branch `anka/<thread_id>-<slug>` via `git switch -c` at thread creation. **Rename it before opening the PR** to `<type>/<short-kebab-description>` (`git branch -m <new>`; if the old name was already pushed, push the new one and delete the old remote branch) — e.g. `feat/thread-timeout-config`, `fix/sse-reconnect-race`, `chore/bump-e2b-sdk`. Pick `<type>` from `feat|fix|chore|docs|refactor|test|perf` by the substance of the diff, never put thread ids, names or dates in it, and do not touch `main`. See `CONTRIBUTING.md` → "Branch naming".
- **Write everything in English**: PR title/body, issue title/body, review comments, commit messages, branch names, docs and comments. Chinese stays in private chat only.
- Open PRs with `gh pr create --draft`.
- Commit identity and the `Ankacloud-Thread` trailer are handled by the `.gitconfig` + `prepare-commit-msg` hook shipped by the control plane; do not modify or override them.
- The GitHub push/PR identity uses a token injected via E2B (the token itself cannot be found in the sandbox); `gh` works normally with `GH_TOKEN=ankacloud-placeholder` as a placeholder.