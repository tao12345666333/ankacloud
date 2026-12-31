"""Tensorlake Sandbox implementation of the SandboxProvider protocol.

Tensorlake (tensorlake.ai) runs one cloud-hypervisor microVM per sandbox. The
control plane (``https://api.tensorlake.ai``, ``Authorization: Bearer <key>``)
handles lifecycle; commands, files and health run through the sandbox's own
management host (``https://<sandbox-id>.sandbox.tensorlake.ai``). Verified
against the live API (Free plan, default image ``tensorlake/ubuntu-minimal``):

- the login user is ``tl-user`` (uid 1000, passwordless sudo) with home
  ``/home/tl-user``; the agent layout assumes ``/home/user``, so ``create``
  makes that directory owned by the login user and every command this adapter
  runs pins ``HOME=/home/user`` and ``XDG_CONFIG_HOME=/home/user/.config``.
- a sandbox is ephemeral unless ``name`` is set; only a named sandbox supports
  suspend/resume, so every sandbox this adapter creates is named. Suspend
  keeps memory, filesystem and running processes (verified: a background
  ``http.server`` survived suspend/resume), and resume is explicit before
  commands are sent. ``timeout_secs`` is an idle threshold: a named sandbox
  suspends when no proxied traffic has been in flight for that long.
- commands are started through ``POST /api/v1/processes/run`` on the sandbox
  management host; it streams Server-Sent Events (``line`` events with a
  ``stream`` field, and a final ``exit_code`` / ``signal``) and closes stdin.
- files are ``PUT`` / ``GET /api/v1/files?path=...`` on the same host. The
  file API acts as the sandbox user, not root, and creates missing parent
  directories; ``/home/user`` is writable once ``create`` chowns it.
- user ports are off by default. ``PATCH /sandboxes/{id}`` adds them to
  ``exposed_ports`` and sets ``allow_unauthenticated_access``; requests then
  route to ``https://<port>-<sandbox-id>.sandbox.tensorlake.ai``. The adapter
  exposes the agent port 8080 at create and keeps user-port exposure
  unauthenticated: Tensorlake's own proxy auth header is ``Authorization``,
  which would collide with ``anka serve``'s own bearer key in the same header
  (the sandbox API is still protected by its ``ANKA_API_KEY``). The flag is
  sandbox-wide, so every port later exposed through ``/portal/`` is public as
  well (reaching it needs only the URL, no credential).
- ``timeout_secs`` cannot be patched after create (PATCH rejects unknown
  fields), so ``set_timeout`` renews the idle timer with a proxied management
  call instead — the documented way traffic keeps a sandbox awake.
- orphan cleanup only considers sandboxes named ``ankacloud-<instance>-*``
  where the instance segment is derived from this control plane's instance id:
  the project may also hold the user's own ``tl sbx create`` machines, another
  control plane's sandboxes, or legacy untagged ``ankacloud-*`` machines, which
  must never be swept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse

import httpx

from ..instance import name_tag
from .base import CommandResult, SandboxHandle
from .catalog import TENSORLAKE as SPEC

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.tensorlake.ai"
DEFAULT_SANDBOX_DOMAIN = "sandbox.tensorlake.ai"
AGENT_HOME = "/home/user"
AGENT_PORT = 8080
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"

#: Longest a create may wait in the capacity queue before Tensorlake fails it.
#: Tensorlake recommends 1800+ (bare-metal hosts can take up to 20 minutes to boot).
MAX_PENDING_SECONDS = 1800
#: Prefix of names this control plane gives its sandboxes; the orphan sweep
#: ignores anything else in the project.
OWNED_NAME_PREFIX = "ankacloud-"

RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
export XDG_CONFIG_HOME="$HOME/.config"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
mkdir -p "$HOME/.config/ankaloop"
VENV={VENV_DIR}
if [ -x "$VENV/bin/anka" ]; then
  ANKA="$VENV/bin/anka"
elif command -v anka >/dev/null 2>&1; then
  ANKA="$(command -v anka)"
else
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
  if command -v python3 >/dev/null 2>&1; then
    "$UV" venv "$VENV" --python "$(command -v python3)"
  else
    "$UV" venv "$VENV" --python 3.12
  fi
  "$UV" pip install --python "$VENV/bin/python" ankaloop
  ANKA="$VENV/bin/anka"
fi
cd "$HOME"
exec "$ANKA" serve --host 0.0.0.0 --port 8080 -w "$HOME" \\
  --api-key "${{ANKA_API_KEY:-}}"
"""


class TensorlakeError(RuntimeError):
    """An error response from the Tensorlake API."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"tensorlake API {status}: {message}")
        self.status = status
        self.message = message


async def _http(api_key: str, base_url: str, method: str, path: str, *,
                params: dict | None = None, json: dict | None = None,
                content: bytes | str | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 60.0) -> httpx.Response:
    """One HTTP call to Tensorlake (kept separate so tests can stub it)."""
    merged = {"Authorization": f"Bearer {api_key}"}
    if headers:
        merged.update(headers)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        return await client.request(method, path, params=params, json=json,
                                    content=content, headers=merged)


def _error_message(response: httpx.Response) -> str:
    text = response.text.strip()
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        for key in ("message", "detail", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict):
                nested = value.get("message") or value.get("detail")
                if isinstance(nested, str) and nested:
                    return nested
    return text or f"HTTP {response.status_code}"


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    raise TensorlakeError(response.status_code, _error_message(response))


async def _json_request(api_key: str, base_url: str, method: str, path: str, *,
                        params: dict | None = None, body: dict | None = None,
                        timeout: float = 60.0) -> dict:
    response = await _http(api_key, base_url, method, path, params=params,
                           json=body, timeout=timeout)
    _raise_for_status(response)
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


async def _collect_run(lines) -> CommandResult:
    """Turn the ``/processes/run`` SSE ``data:`` frames into a CommandResult.

    A timeout ends the process with ``signal: 9, reason: "timed_out"`` and is
    reported as exit code 124 (the convention other providers in this repo
    use); any other signal maps to 128 + signal. Tensorlake also flags an OOM
    kill with ``oom_killed: true`` — record that in stderr so a 1 GB sandbox
    failure is diagnosable from the command result alone.
    """
    stdout: list[str] = []
    stderr: list[str] = []
    exit_code: int | None = None
    async for raw in lines:
        line = raw.strip() if isinstance(raw, str) else raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if "line" in event:
            target = stderr if event.get("stream") == "stderr" else stdout
            target.append(str(event["line"]))
            continue
        if event.get("oom_killed"):
            stderr.append("process killed by the OOM killer")
        reason = str(event.get("reason") or "")
        if event.get("exit_code") is not None:
            exit_code = int(event["exit_code"])
        elif reason == "timed_out":
            exit_code = 124
        elif event.get("signal") is not None:
            exit_code = 128 + int(event["signal"])
    if exit_code is None:
        exit_code = 1

    def _join(parts: list[str]) -> str:
        return "\n".join(parts) + ("\n" if parts else "")

    return CommandResult(exit_code, _join(stdout), _join(stderr))


async def _run_process(api_key: str, sandbox_url: str, body: dict, *,
                       timeout: float) -> CommandResult:
    """Run one command through ``POST /api/v1/processes/run`` and read its SSE stream."""
    url = f"{sandbox_url.rstrip('/')}/api/v1/processes/run"
    headers = {"Authorization": f"Bearer {api_key}"}
    limits = httpx.Timeout(connect=30.0, read=float(timeout) + 120.0, write=60.0, pool=30.0)
    try:
        async with httpx.AsyncClient(timeout=limits) as client:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                if response.status_code >= 400:
                    await response.aread()
                    _raise_for_status(response)
                return await _collect_run(response.aiter_lines())
    except TensorlakeError:
        raise
    except httpx.HTTPError as exc:
        raise RuntimeError(f"tensorlake exec failed: {type(exc).__name__}: {exc}") from exc


def _sandbox_domain(sandbox_id: str, ingress_endpoint: str | None,
                    sandbox_url: str | None) -> str:
    """The sandbox domain to build ``https://<port>-<id>.<domain>`` from.

    Reads ``ingress_endpoint`` first (the API asks callers to prefer it over
    hardcoding ``*.sandbox.tensorlake.ai``), then ``sandbox_url``.
    """
    for raw in (ingress_endpoint, sandbox_url):
        if not raw:
            continue
        host = urlparse(raw if "://" in raw else f"https://{raw}").hostname
        if not host:
            continue
        prefix = f"{sandbox_id}."
        return host[len(prefix):] if host.startswith(prefix) else host
    return DEFAULT_SANDBOX_DOMAIN


def _created_timestamp(sandbox: dict) -> float | None:
    raw = sandbox.get("created_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) / 1000.0  # milliseconds since epoch
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


class TensorlakeSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, sandbox_id: str, *, api_key: str, base_url: str,
                 sandbox_url: str | None = None, ingress_endpoint: str | None = None,
                 exposed_ports: list | set | None = None,
                 template: str | None = None) -> None:
        self._sandbox_id = sandbox_id
        self._api_key = api_key
        self._base_url = base_url
        self._domain = _sandbox_domain(sandbox_id, ingress_endpoint, sandbox_url)
        self._sandbox_url = (sandbox_url or f"https://{sandbox_id}.{self._domain}").rstrip("/")
        self._exposed_ports = {int(port) for port in (exposed_ports or [])}
        self._template = template
        # Every non-E2B provider installs and starts ankaloop at create time.
        self.used_bootstrap = True

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._sandbox_id

    @property
    def sandbox_url(self) -> str:
        """The sandbox's management URL (commands, files, health)."""
        return self._sandbox_url

    @property
    def template(self) -> str | None:
        return self._template

    @property
    def agent_url(self) -> str | None:
        return self.url_for(AGENT_PORT)

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        pass  # derived from the sandbox id; nothing to remember

    def url_for(self, port: int) -> str | None:
        """The exposed port's public URL, derived from the sandbox id."""
        port = int(port)
        if port not in self._exposed_ports:
            return None
        return f"https://{port}-{self._sandbox_id}.{self._domain}"

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Add ``port`` to the sandbox's exposed port allowlist (idempotent)."""
        port = int(port)
        ports = sorted(self._exposed_ports | {port})
        data = await _json_request(
            self._api_key, self._base_url, "PATCH", f"/sandboxes/{self._sandbox_id}",
            body={"exposed_ports": ports, "allow_unauthenticated_access": True},
            timeout=60.0,
        )
        exposed = data.get("exposed_ports") if isinstance(data, dict) else None
        if isinstance(exposed, list):
            self._exposed_ports = {int(p) for p in exposed}
        else:
            self._exposed_ports = set(ports)
        self._exposed_ports.add(port)
        return self.url_for(port) or f"https://{port}-{self._sandbox_id}.{self._domain}"

    async def wait_ready(self, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            try:
                result = await self.run("curl -fs -m 5 localhost:8080/api/v1/health",
                                        timeout=30)
                if result.ok:
                    return
                last_error = f"exit={result.exit_code} stderr={result.stderr.strip()[:200]}"
            except Exception as exc:  # transport, sandbox still starting
                last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        # Both the config and the agent layout live under /home/user; the
        # image's own user home is /home/tl-user.
        env = {**(envs or {}), "HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        limit = max(1, int(timeout))
        body = {
            "command": "bash",
            "args": ["-lc", cmd],
            "env": env,
            "working_dir": cwd or AGENT_HOME,
            "timeout": limit,
        }
        return await _run_process(self._api_key, self._sandbox_url, body, timeout=limit)

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        response = await _http(
            self._api_key, self._sandbox_url, "PUT", "/api/v1/files",
            params={"path": path}, content=payload,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120.0,
        )
        _raise_for_status(response)

    async def files_read(self, path: str) -> str:
        response = await _http(
            self._api_key, self._sandbox_url, "GET", "/api/v1/files",
            params={"path": path}, timeout=120.0,
        )
        if response.status_code == 404:
            raise FileNotFoundError(path)
        _raise_for_status(response)
        return response.content.decode("utf-8", "replace")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60, cwd=AGENT_HOME, envs=envs,
        )

    async def pause(self) -> None:
        response = await _http(
            self._api_key, self._base_url, "POST",
            f"/sandboxes/{self._sandbox_id}/suspend", timeout=60.0,
        )
        _raise_for_status(response)

    async def kill(self) -> None:
        response = await _http(
            self._api_key, self._base_url, "DELETE",
            f"/sandboxes/{self._sandbox_id}", timeout=60.0,
        )
        if response.status_code == 404:
            return
        _raise_for_status(response)


class TensorlakeSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()
        self._api_key = str(settings.get("api_key") or "").strip()
        self._base_url = ((settings.get("base_url") or "").strip()
                          or DEFAULT_BASE_URL).rstrip("/")

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def default_template(self) -> str | None:
        return (self.settings.get("image") or "").strip() or None

    def _size(self, vcpu: int | None, ram_mb: int | None) -> tuple[int, int]:
        cpu = int(self.settings.get("vcpu") or 1) if vcpu is None else int(vcpu)
        mem = int(self.settings.get("ram_mb") or 1024) if ram_mb is None else int(ram_mb)
        cpu = max(1, cpu)
        # Tensorlake requires 1024-8192 MB per CPU core; the project editor
        # allows vcpu and ram_mb to be set independently, so clamp here instead
        # of letting a create fail with a 400/422.
        return cpu, min(max(mem, 1024 * cpu), 8192 * cpu)

    def _handle(self, data: dict, *, template: str | None = None,
                exposed_ports: list | None = None) -> TensorlakeSandbox:
        sandbox_id = str(data.get("sandbox_id") or data.get("id") or "")
        if not sandbox_id:
            raise RuntimeError(f"tensorlake create returned no sandbox id: {data!r}")
        ports = exposed_ports if exposed_ports is not None else data.get("exposed_ports")
        return TensorlakeSandbox(
            sandbox_id,
            api_key=self._api_key,
            base_url=self._base_url,
            sandbox_url=data.get("sandbox_url"),
            ingress_endpoint=data.get("ingress_endpoint"),
            exposed_ports=ports,
            template=template if template is not None else data.get("image"),
        )

    async def _get(self, sandbox_id: str) -> dict:
        return await _json_request(self._api_key, self._base_url, "GET",
                                   f"/sandboxes/{sandbox_id}")

    async def _wait_running(self, sandbox_id: str, *, timeout: float) -> dict:
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            data = await self._get(sandbox_id)
            status = str(data.get("status") or "").lower()
            if status == "running":
                return data
            if status in ("terminated", "archived"):
                raise RuntimeError(
                    f"tensorlake sandbox {sandbox_id} ended before running "
                    f"(status={status}, reason={data.get('termination_reason') or data.get('outcome')!r})"
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"tensorlake sandbox {sandbox_id} not running after {timeout}s "
                    f"(status={status or 'unknown'})"
                )
            await asyncio.sleep(1.0)

    def _owned_name(self) -> str:
        suffix = uuid.uuid4().hex[:8]
        tag = name_tag(self._instance_id)
        if tag:
            return f"{OWNED_NAME_PREFIX}{tag}-{suffix}"
        return f"{OWNED_NAME_PREFIX}{suffix}"

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> TensorlakeSandbox:
        requested_image = template if template is not None else self.default_template()
        cpu, mem = self._size(vcpu, ram_mb)
        body: dict = {
            "name": self._owned_name(),
            "resources": {"cpus": cpu, "memory_mb": mem},
            "timeout_secs": max(60, int(timeout)),
            "exposed_ports": [AGENT_PORT],
            "allow_unauthenticated_access": True,
            "max_pending_secs": MAX_PENDING_SECONDS,
            "wait": True,
        }
        if requested_image:
            body["image"] = requested_image
        data = await _json_request(self._api_key, self._base_url, "POST", "/sandboxes",
                                   body=body, timeout=float(MAX_PENDING_SECONDS + 60))
        sandbox_id = str(data.get("sandbox_id") or data.get("id") or "")
        if not sandbox_id:
            raise RuntimeError(f"tensorlake create returned no sandbox id: {data!r}")
        exposed = data.get("exposed_ports")
        if not exposed:
            exposed = [AGENT_PORT]
        handle = self._handle(data, template=requested_image, exposed_ports=exposed)
        try:
            if str(data.get("status") or "").lower() != "running":
                data = await self._wait_running(sandbox_id, timeout=MAX_PENDING_SECONDS)
                handle = self._handle(data, template=requested_image, exposed_ports=exposed)
            # The image's user home is /home/tl-user; create the agent
            # layout's /home/user owned by the login user before anything
            # writes into it. Official images run as tl-user (passwordless
            # sudo); a custom image may run as root, where sudo may not exist.
            home = shlex.quote(AGENT_HOME)
            prepared = await handle.run(
                f"uid=\"$(id -u)\"; "
                f"if [ \"$uid\" = 0 ]; then "
                f"mkdir -p {home} && chown \"$uid:$(id -g)\" {home}; "
                f"else "
                f"sudo mkdir -p {home} && sudo chown \"$uid:$(id -g)\" {home}; "
                f"fi",
                timeout=60, cwd="/",
            )
            if not prepared.ok:
                raise RuntimeError(
                    f"tensorlake: could not create {AGENT_HOME} (the image must run as "
                    f"root or have a passwordless-sudo user such as tl-user): "
                    f"{prepared.stderr.strip()[:300]}"
                )
            if config_toml is not None:
                await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml",
                                         config_toml)
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG, envs=envs)
            return handle
        except Exception:
            # The caller never got the handle, so kill the sandbox here
            # instead of leaving it for the orphan sweep.
            try:
                await self.kill_id(sandbox_id)
            except Exception as exc:  # best effort
                logger.warning("tensorlake: cleanup of %s failed: %r", sandbox_id, exc)
            raise

    async def connect(self, sandbox_id: str, *, timeout: float) -> TensorlakeSandbox:
        deadline = time.monotonic() + max(1.0, timeout)
        resume_sent = False
        data = await self._get(sandbox_id)
        while True:
            status = str(data.get("status") or "").lower()
            if status == "running":
                return self._handle(data)
            if status in ("terminated", "archived"):
                raise RuntimeError(f"tensorlake sandbox {sandbox_id} is {status}")
            if status in ("suspended", "resume_failed") and not resume_sent:
                wait_ms = max(0, min(30000, int(timeout * 1000)))
                response = await _http(
                    self._api_key, self._base_url, "POST",
                    f"/sandboxes/{sandbox_id}/resume",
                    params={"wait_ms": str(wait_ms)}, timeout=float(timeout) + 10,
                )
                _raise_for_status(response)
                resume_sent = True
                if response.status_code == 200:
                    data = await self._get(sandbox_id)
                    if str(data.get("status") or "").lower() == "running":
                        return self._handle(data)
                    continue
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"tensorlake sandbox {sandbox_id} not running after {timeout}s "
                    f"(status={status or 'unknown'})"
                )
            await asyncio.sleep(1.0)
            data = await self._get(sandbox_id)

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Reset the sandbox's idle timer with a proxied management request.

        ``timeout_secs`` is fixed at create and cannot be patched, but the
        timeout is an idle threshold and any request through the sandbox proxy
        counts as activity. The reconciler calls this while a turn runs so a
        silent model call cannot suspend the sandbox underneath it.
        """
        data = await self._get(sandbox_id)
        if str(data.get("status") or "").lower() in ("terminated", "archived"):
            raise RuntimeError(f"tensorlake sandbox {sandbox_id} is terminated")
        handle = self._handle(data)
        response = await _http(
            self._api_key, handle.sandbox_url, "GET", "/api/v1/health", timeout=30.0,
        )
        _raise_for_status(response)

    async def kill_id(self, sandbox_id: str) -> bool:
        response = await _http(
            self._api_key, self._base_url, "DELETE", f"/sandboxes/{sandbox_id}", timeout=60.0,
        )
        if response.status_code == 404:
            return True
        _raise_for_status(response)
        return True

    async def ping(self) -> str:
        data = await _json_request(self._api_key, self._base_url, "GET", "/sandboxes",
                                   params={"limit": 100})
        counts = data.get("counts") if isinstance(data, dict) else None
        total = counts.get("total") if isinstance(counts, dict) else None
        if total is None:
            # ``counts`` is present in the live response but not in the
            # documented schema; fall back to walking the pages.
            total = len(data.get("sandboxes") or []) if isinstance(data, dict) else 0
            cursor = data.get("next_cursor") if isinstance(data, dict) else None
            seen: set[str] = set()
            while cursor and cursor not in seen:
                seen.add(cursor)
                page = await _json_request(self._api_key, self._base_url, "GET",
                                           "/sandboxes", params={"limit": 100, "cursor": cursor})
                total += len(page.get("sandboxes") or [])
                cursor = page.get("next_cursor")
        return f"{int(total)} sandbox(es) in the account"

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        tag = name_tag(self._instance_id)
        if not tag:
            return []
        owned_prefix = f"{OWNED_NAME_PREFIX}{tag}-"
        cutoff = time.time() - min_age
        orphans: list[str] = []
        seen_orphans: set[str] = set()
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await _json_request(self._api_key, self._base_url, "GET", "/sandboxes",
                                       params=params)
            for sandbox in page.get("sandboxes") or []:
                if not isinstance(sandbox, dict):
                    continue
                # Only sandboxes this control plane created: the project may
                # also hold the user's own `tl sbx create` machines, another
                # control plane's sandboxes, or legacy untagged ones, which
                # must never be swept.
                if not str(sandbox.get("name") or "").startswith(owned_prefix):
                    continue
                sandbox_id = str(sandbox.get("id") or sandbox.get("sandbox_id") or "")
                if not sandbox_id or sandbox_id in referenced or sandbox_id in seen_orphans:
                    continue
                status = str(sandbox.get("status") or "").lower()
                if status in ("terminated", "archived"):
                    continue
                created = _created_timestamp(sandbox)
                if created is None or created > cutoff:
                    continue
                seen_orphans.add(sandbox_id)
                orphans.append(sandbox_id)
            cursor = page.get("next_cursor")
            if not cursor or cursor in seen_cursors:
                return orphans
            seen_cursors.add(cursor)

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        killed = 0
        for sandbox_id in sandbox_ids:
            try:
                if await self.kill_id(sandbox_id):
                    killed += 1
            except Exception as exc:
                logger.warning("tensorlake: terminating orphan %s failed: %r",
                               sandbox_id, exc)
        return killed
