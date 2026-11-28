# Contributing to ankacloud

Thanks for considering a contribution. This repository follows a few conventions — read this before you start and you'll save everyone round-trips.

## Workflow

1. Pick or open an issue (or discuss direction before opening a large PR).
2. Branch from `main`: `git switch -c <your-branch>`, then name it per [Branch naming](#branch-naming) below. Never commit to `main`.
   - Inside an ankacloud sandbox the control plane creates a starter branch named `anka/<thread_id>-<slug>`. **Treat that name as provisional**: before opening the PR, rename it to match the actual change (see below).
3. Make the smallest correct change: no drive-by refactors, no unrelated dependencies, keep local style.
4. Run the tests and keep them green (see below). CI runs `uv run pytest -q` on pull requests and pushes to `main`.
5. Open a PR (inside an ankacloud sandbox, use `gh pr create --draft`).
6. Merging and tagging are done by the maintainer.

## Branch naming

Branch names describe the change, not the tooling that produced them. Work under any
provisional name while you explore; **before opening a PR, rename the branch to reflect the
actual diff** (judge it from the final `git diff main...HEAD`, not from the files you happened
to touch):

```bash
git branch -m fix/sse-reconnect-race              # rename locally
git push -u origin fix/sse-reconnect-race         # push the new name
git push origin --delete anka/<thread_id>-<slug>  # drop the old remote branch, if it was pushed
```

Format: `<type>/<short-kebab-description>`

- `<type>` is one of `feat`, `fix`, `chore`, `docs`, `refactor`, `test`, `perf` — pick it by the
  **substance** of the change, not by the kind of file edited (translating docs is `docs/...`,
  not `chore/...`; a behavior change is `feat/...` or `fix/...` even if it only touches one test).
- `<short-kebab-description>` is lowercase kebab-case, ideally ≤5 words, and says what changed.
- Do **not** put thread ids, people's names, or dates in the branch name. The old
  `anka/<thread_id>-<slug>` convention is retired — it only survives as the provisional name the
  control plane creates, and every PR must rename away from it.

Good:

- `feat/thread-timeout-config` — adds per-thread timeout configuration
- `fix/sse-reconnect-race` — fixes a race in the SSE reconnect path
- `docs/readme-english` — translates the README to English
- `chore/bump-e2b-sdk` — dependency bump

Bad:

- `anka/2a121c21-ankacloud-contributing-a` — thread id + truncated title, says nothing about the diff
- `alice/fix` — a name, no change described
- `update` / `fix-2026-11-05` — no type prefix, no content, or a date instead of a description
- `docs/bump-e2b-sdk` — type does not match the substance (this is a `chore`)

## Language

Everything that lands in this repository is written in English: PR titles and bodies, issue
titles and bodies, review comments, commit messages, branch names, and all docs/code comments.
Chinese is fine in private chat, not in repository text.

## Environment & toolchain

- Python ≥ 3.11; the toolchain is **uv-only** (do not `pip install` manually):
  ```bash
  uv sync --frozen          # install deps (incl. dev group) from uv.lock
  uv run pytest -q          # all unit tests are fakes — no external services/keys
  ```
- Changing dependencies: update `pyproject.toml`, then run `uv lock` (this updates `uv.lock`; commit it too).

## Testing conventions

- All unit tests use fakes (`tests/conftest.py`); they never call real E2B / LLM / network.
- When not changing behavior, add as few tests as possible; when adding a feature **you must** add tests, still on the fake path.
- Keep the suite warning-free: `uv run pytest -q` should pass cleanly (currently no warnings).
- Test markers: do not put `@pytest.mark.asyncio` on synchronous tests (`pytest.ini` already sets `asyncio_mode = auto`).

## Code style

- Python 3.11+, type annotations in the style already used across the repo.
- No unrelated formatting churn; keep the `ankacloud/` sub-package responsibilities clear:
  `threads/` (session state machine), `sandbox/` (sandbox provider), `events/` (event stream), `memory/` (memory API), `github/` (credentials & bootstrap), `projects/`, `web/` (UI).

## Commit messages

- Use a clear one-line summary, add a body when the why matters.
- Inside an ankacloud sandbox, the commit identity and `Ankacloud-Thread` trailer are handled by the control plane — do not override them. The in-repo `.gitconfig` + `prepare-commit-msg` hook appends the trailer automatically.

## Documentation

- [README.md](README.md) stays short: it is the pitch plus a quick start. Depth belongs in `docs/` —
  [configuration](docs/configuration.md), [deployment](docs/deployment.md),
  [telegram](docs/telegram.md), [architecture](docs/architecture.md) — or in
  [deploy/README.md](deploy/README.md) for bare-metal operations.
- Behavior-level changes should update the matching page under `docs/`; UI-only or wording changes
  need no doc change.
- New environment variables must be registered in `deploy/env.example` (keep it consistent with
  `ankacloud/config.py`) and described in `docs/configuration.md`.

## Security

If you find a security-sensitive bug — sandbox escape, credential leak, cross-thread data access, etc. — **do not** open a public issue. Use the private channel described in [SECURITY.md](SECURITY.md).