"""Git identity + trailer hook written into sandboxes (docs/PROJECTS.md §5).

Mirrors what Amp installs in orbs (§4.0) but authored for ankacloud: the
commit author is the token owner (§4.2 user token), and a
``prepare-commit-msg`` hook appends the ``Ankacloud-Thread`` trailer linking
the commit back to its thread.
"""

import shlex

HOOKS_DIR = "/home/user/.config/ankacloud/githooks"
GITCONFIG_PATH = "/home/user/.gitconfig"
HOOK_PATH = f"{HOOKS_DIR}/prepare-commit-msg"

# Ported from scripts/p0_github_push.py (verified in P0): skip merge/squash,
# append trailers idempotently via git interpret-trailers.
HOOK_TEMPLATE = """#!/bin/sh
set -eu
case "${{2:-}}" in merge|squash) exit 0 ;; esac
for t in {trailers}; do
  grep -Fqx "$t" "$1" || git interpret-trailers --in-place --trailer "$t" "$1"
done
"""


def render_hook(*, thread_url: str) -> str:
    trailers = [f"Ankacloud-Thread: {thread_url}"]
    return HOOK_TEMPLATE.format(trailers=" ".join(shlex.quote(t) for t in trailers))


def render_gitconfig(name: str | None = None, email: str | None = None,
                     hooks_path: str = HOOKS_DIR) -> str:
    lines: list[str] = []
    if name and email:
        lines += ["[user]", f"\tname = {name}", f"\temail = {email}"]
    lines += [
        '[url "https://github.com/"]',
        "\tinsteadOf = git@github.com:",
        "\tinsteadOf = ssh://git@github.com/",
        "[core]",
        f"\thooksPath = {hooks_path}",
        "",
    ]
    return "\n".join(lines)


async def install(sandbox, *, name: str | None = None, email: str | None = None,
                  thread_url: str = "") -> None:
    """Write .gitconfig + hook into the sandbox.

    Without a known identity the [user] section is omitted and git falls
    back to GIT_AUTHOR_NAME/EMAIL.
    """
    await sandbox.files_write(HOOK_PATH, render_hook(thread_url=thread_url))
    await sandbox.files_write(GITCONFIG_PATH, render_gitconfig(name, email))
    await sandbox.run(f"chmod +x {shlex.quote(HOOK_PATH)}", timeout=15)