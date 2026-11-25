"""P0 check for the GitHub credential channel (docs/PROJECTS.md §4.1):

E2B Secrets + ``network.rules`` header injection, exercised from inside a
real sandbox with a *dummy* secret value — no GitHub token is needed and
none leaves the control plane. Verifies:

  1. a header built from ``Secret.fill()`` reaches the destination with the
     real value (and overrides a same-named header the sandbox sent itself)
  2. git / curl / python trust the proxy's TLS interception for github.com
  3. api.github.com sees the injected ``Authorization`` (expects 401 "Bad
     credentials" — i.e. the header arrived — not "Requires authentication")
  4. ``Secret.update`` rotates the value for a running sandbox

Run: uv run python scripts/p0_e2b_secrets.py
"""

import asyncio
import json
import os
import secrets
import shlex
import sys

from e2b import AsyncSandbox, AsyncSecret, Secret

ECHO_HOST = "httpbin.org"
PUBLIC_REPO = "https://github.com/tao12345666333/ankaloop"


async def run(sandbox: AsyncSandbox, cmd: str) -> tuple[int, str]:
    try:
        proc = await sandbox.commands.run(cmd, timeout=60)
        return proc.exit_code, (proc.stdout + proc.stderr)
    except Exception as exc:  # CommandExitException carries the output
        return getattr(exc, "exit_code", 1), (getattr(exc, "stdout", "") or "") + (getattr(exc, "stderr", "") or str(exc))


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'ok' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return ok


async def main() -> int:
    name = f"ankacloud-p0-{secrets.token_hex(4)}"
    v1 = f"v1-{secrets.token_hex(8)}"
    v2 = f"v2-{secrets.token_hex(8)}"
    await AsyncSecret.create(name, v1)
    print(f"secret {name} created", flush=True)

    rules = {
        ECHO_HOST: [{"transform": {"headers": {"Authorization": f"Basic {Secret.fill(name)}"}}}],
        "github.com": [{"transform": {"headers": {"X-Ankacloud-Test": Secret.fill(name)}}}],
        "api.github.com": [{"transform": {"headers": {"Authorization": f"Bearer {Secret.fill(name)}"}}}],
    }
    kwargs: dict = {"timeout": 300, "network": {"rules": rules}}
    if os.environ.get("E2B_DOMAIN"):
        kwargs["domain"] = os.environ["E2B_DOMAIN"]
    sandbox = await AsyncSandbox.create(**kwargs)
    print(f"sandbox {sandbox.sandbox_id} created", flush=True)
    results: list[bool] = []
    try:
        _, env = await run(sandbox, "env | grep -i -E 'CA_BUNDLE|SSL_CERT|CAINFO|EXTRA_CA' || true")
        print("CA-related env in sandbox:", env.strip() or "<none>", flush=True)

        # 1. injection + override
        code, out = await run(sandbox, f"curl -fsS -H 'Authorization: token sandbox-sent-this' https://{ECHO_HOST}/headers")
        auth = ""
        try:
            auth = json.loads(out)["headers"].get("Authorization", "")
        except Exception:
            pass
        results.append(check("header injected from secret", auth == f"Basic {v1}", f"exit={code} Authorization={auth!r}"))

        # 2. TLS trust through the intercepting proxy
        code, out = await run(sandbox, f"GIT_TERMINAL_PROMPT=0 git ls-remote {shlex.quote(PUBLIC_REPO)} HEAD")
        results.append(check("git trusts proxy TLS (github.com)", code == 0 and "HEAD" in out, out.strip()[:120]))
        code, out = await run(sandbox, "python3 -c \"import urllib.request;print(urllib.request.urlopen('https://github.com/robots.txt').status)\"")
        results.append(check("python trusts proxy TLS (github.com)", code == 0 and out.strip() == "200", out.strip()[:120]))

        # 3. api.github.com sees the header
        code, out = await run(sandbox, "curl -sS https://api.github.com/user")
        msg = ""
        try:
            msg = json.loads(out).get("message", "")
        except Exception:
            pass
        results.append(check("api.github.com received injected Authorization", msg == "Bad credentials", f"message={msg!r}"))

        # 4. rotation without restart
        await AsyncSecret.update(name, v2)
        code, out = await run(sandbox, f"curl -fsS https://{ECHO_HOST}/headers")
        auth = ""
        try:
            auth = json.loads(out)["headers"].get("Authorization", "")
        except Exception:
            pass
        results.append(check("Secret.update visible to running sandbox", auth == f"Basic {v2}", f"Authorization={auth!r}"))
    finally:
        await sandbox.kill()
        await AsyncSecret.destroy(name)
        print("cleaned up sandbox + secret", flush=True)

    print("\nRESULT:", "ALL OK" if all(results) else "SOME CHECKS FAILED", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
