"""P0 end-to-end check for GitHub write access from a sandbox (docs/PROJECTS.md §9).

Takes a GitHub token from GITHUB_TOKEN (fine-grained PAT or App user token),
stores it as two E2B secrets (§4.1: Basic form for github.com, Bearer form
for api.github.com), creates a sandbox whose network rules inject them, and
inside the sandbox — which never sees the token —:

  clone private repo -> set git identity + trailer hook -> commit -> push
  branch -> `gh pr create --draft` -> `gh api user`

Then cleans up from the control plane: close PR, delete branch, destroy
secrets, kill sandbox.

Run: uv run python scripts/p0_github_push.py [owner/repo]
"""

import asyncio
import base64
import json
import os
import secrets
import shlex
import sys

import httpx
from e2b import AsyncSandbox, AsyncSecret, Secret

REPO = sys.argv[1] if len(sys.argv) > 1 else "tao12345666333/ankacloud"
GH_VERSION = "2.86.0"
WORKDIR = "/home/user/workspace/repo"

HOOK = """#!/bin/sh
set -eu
case "${2:-}" in merge|squash) exit 0 ;; esac
for t in "Co-authored-by: ankaloop <ankaloop@users.noreply.github.com>" "Ankacloud-Thread: p0-test"; do
  grep -Fqx "$t" "$1" || git interpret-trailers --in-place --trailer "$t" "$1"
done
"""


async def run(sandbox: AsyncSandbox, cmd: str, *, timeout: int = 120, cwd: str | None = None) -> tuple[int, str]:
    try:
        proc = await sandbox.commands.run(cmd, timeout=timeout, cwd=cwd)
        return proc.exit_code, proc.stdout + proc.stderr
    except Exception as exc:
        return getattr(exc, "exit_code", 1), (getattr(exc, "stdout", "") or "") + (getattr(exc, "stderr", "") or str(exc))


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'ok' if ok else 'FAIL'}] {name}" + (f" — {detail[:300]}" if detail else ""), flush=True)
    return ok


async def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN not set", file=sys.stderr)
        return 2
    api = httpx.AsyncClient(base_url="https://api.github.com", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    me = (await api.get("/user")).json()
    login, name, email = me["login"], me.get("name") or me["login"], me.get("email") or f"{me['id']}+{me['login']}@users.noreply.github.com"
    print(f"token identity: {login} <{email}>", flush=True)

    tid = secrets.token_hex(4)
    s_basic, s_bearer = f"ankacloud-gh-{tid}-basic", f"ankacloud-gh-{tid}-bearer"
    await AsyncSecret.create(s_basic, base64.b64encode(f"x-access-token:{token}".encode()).decode())
    await AsyncSecret.create(s_bearer, token)
    rules = {
        "github.com": [{"transform": {"headers": {"Authorization": f"Basic {Secret.fill(s_basic)}"}}}],
        "api.github.com": [{"transform": {"headers": {"Authorization": f"Bearer {Secret.fill(s_bearer)}"}}}],
    }
    kwargs: dict = {"timeout": 600, "network": {"rules": rules}, "envs": {"GH_TOKEN": "ankacloud-placeholder"}}
    if os.environ.get("E2B_DOMAIN"):
        kwargs["domain"] = os.environ["E2B_DOMAIN"]
    sandbox = await AsyncSandbox.create(**kwargs)
    print(f"sandbox {sandbox.sandbox_id}", flush=True)

    branch = f"anka/p0-test-{tid}"
    pr_number: int | None = None
    results: list[bool] = []
    try:
        # toolchain: gh (default template has git but not gh)
        code, out = await run(sandbox, "command -v gh || (curl -fsSL https://github.com/cli/cli/releases/download/v%s/gh_%s_linux_amd64.tar.gz | tar -xz -C /tmp && sudo install /tmp/gh_%s_linux_amd64/bin/gh /usr/local/bin/gh && gh --version)" % (GH_VERSION, GH_VERSION, GH_VERSION), timeout=180)
        results.append(check("gh available", code == 0, out.strip()))

        # identity + hook (§5)
        await sandbox.files.write("/home/user/.config/ankacloud/githooks/prepare-commit-msg", HOOK)
        code, out = await run(sandbox, "chmod +x /home/user/.config/ankacloud/githooks/prepare-commit-msg && git config --global user.name %s && git config --global user.email %s && git config --global core.hooksPath /home/user/.config/ankacloud/githooks && git config --global url.https://github.com/.insteadOf git@github.com:" % (shlex.quote(name), shlex.quote(email)))
        results.append(check("git identity + hooks configured", code == 0, out.strip()))

        # token never in the sandbox
        code, out = await run(sandbox, "env | grep -c github_pat_ || true; grep -rl github_pat_ /home/user 2>/dev/null | head -1 || true")
        results.append(check("no token in sandbox env/home", out.strip() == "0", out.strip()))

        # clone private repo
        code, out = await run(sandbox, f"mkdir -p /home/user/workspace && GIT_TERMINAL_PROMPT=0 git clone --depth 20 https://github.com/{REPO} {WORKDIR}", timeout=180)
        results.append(check("clone private repo via injected Basic auth", code == 0, out.strip()))
        if code != 0:
            return 1

        # commit + push
        code, out = await run(sandbox, f"git switch -c {branch} && echo 'p0 {tid}' > .ankacloud-p0-test && git add .ankacloud-p0-test && git commit -q -m 'chore: ankacloud p0 push test' && git log -1 --format=%B", cwd=WORKDIR)
        results.append(check("commit with trailers from hook", code == 0 and "Ankacloud-Thread: p0-test" in out and "Co-authored-by: ankaloop" in out, out.strip()))
        code, out = await run(sandbox, f"GIT_TERMINAL_PROMPT=0 git push -u origin {branch}", timeout=120, cwd=WORKDIR)
        results.append(check("push branch", code == 0, out.strip()))

        # gh via placeholder token
        code, out = await run(sandbox, "gh api user --jq .login", cwd=WORKDIR)
        results.append(check("gh api user via injected Bearer", code == 0 and out.strip() == login, out.strip()))
        code, out = await run(sandbox, f"gh pr create --draft --head {branch} --title 'chore: ankacloud p0 push test (auto-closed)' --body 'Created from an E2B sandbox by scripts/p0_github_push.py; closed automatically.'", timeout=60, cwd=WORKDIR)
        results.append(check("gh pr create --draft", code == 0 and "/pull/" in out, out.strip()))
        if code == 0 and "/pull/" in out:
            pr_number = int(out.strip().rsplit("/", 1)[1])
            pr = (await api.get(f"/repos/{REPO}/pulls/{pr_number}")).json()
            commit = (await api.get(f"/repos/{REPO}/pulls/{pr_number}/commits")).json()[0]["commit"]
            results.append(check("PR author is the token user", pr["user"]["login"] == login, f"author={pr['user']['login']} commit_author={commit['author']['name']} <{commit['author']['email']}>"))
    finally:
        print("cleaning up…", flush=True)
        if pr_number:
            r = await api.patch(f"/repos/{REPO}/pulls/{pr_number}", json={"state": "closed"})
            print(f"  PR #{pr_number} closed: {r.status_code}", flush=True)
        r = await api.delete(f"/repos/{REPO}/git/refs/heads/{branch}")
        print(f"  branch {branch} deleted: {r.status_code}", flush=True)
        await sandbox.kill()
        await AsyncSecret.destroy(s_basic)
        await AsyncSecret.destroy(s_bearer)
        await api.aclose()
        print("  sandbox + secrets destroyed", flush=True)

    print("\nRESULT:", "ALL OK" if all(results) else "SOME CHECKS FAILED", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
