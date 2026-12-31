"""KookaBox implementation of the SandboxProvider protocol.

KookaBox (kookabox.dev) runs one Linux box per thread behind a single REST API
(``https://api.kookabox.dev``, ``Authorization: Bearer``). Verified against the
live API:

- a box is Full Linux (``microvm``: its own kernel, passwordless ``sudo``,
  ``apt`` and Docker) or Light (``gvisor``: no ``sudo``). Commands run as
  ``sandbox`` (uid 1000, home ``/home/sandbox``); the agent layout assumes
  ``/home/user``, so ``create`` makes that directory writable for the user.
- the API refuses ``HOME``, ``PATH`` and ``KOOKA_*`` as variables, so ``HOME``
  and ``XDG_CONFIG_HOME`` are exported at the start of every command.
- the sandbox's variables are stored as box secrets: KookaBox gives them to
  every command and program, also after a cold start.
- a paused or sleeping box keeps its memory and processes, and a paused one
  rejects exec with ``409 box_not_running``, so ``connect()`` starts it first.
  After a stop, or when the programs could not be kept, files stay but
  processes end, so ``connect()`` starts ``anka serve`` again.
- a box falls asleep after ``sleep_after_seconds`` without use, and a process
  that only waits (a silent LLM call) is not use. A command is, so
  ``set_timeout()`` runs one while a turn runs.
- preview URLs follow from the box id and are created private: requests need
  the box's key in ``X-Kookabox-Key``. ``Authorization`` reaches the app.
- the API limits calls per minute. ``429`` is retried after
  ``Retry-After``, and ``connect()`` reuses a box it has just seen running,
  because the portal connects for every request it proxies.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid

import httpx

from ..instance import is_owner, owner_metadata
from .base import CommandResult, SandboxHandle
from .catalog import KOOKABOX as SPEC

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.kookabox.dev"
AGENT_HOME = "/home/user"
AGENT_PORT = 8080
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"

#: KookaBox caps one command at 15 minutes (programs have no limit).
MAX_EXEC_SECONDS = 900
#: Sleep after this long without use: the backstop for a lost control-plane
#: row.
SLEEP_AFTER_SECONDS = 3600
#: How long ``connect()`` trusts a box it has seen running.
RECENT_SECONDS = 15.0
#: Tries for a rate-limited call, and the longest wait between two of them.
RATE_LIMIT_TRIES = 3
RATE_LIMIT_MAX_WAIT = 30.0
#: Prefix of names this control plane gives its boxes; the orphan sweep
#: ignores anything else in the account.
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
    "$UV" venv --clear "$VENV" --python "$(command -v python3)"
  else
    "$UV" venv --clear "$VENV" --python 3.12
  fi
  "$UV" pip install --python "$VENV/bin/python" ankaloop
  ANKA="$VENV/bin/anka"
fi
cd "$HOME"
exec "$ANKA" serve --host 0.0.0.0 --port {AGENT_PORT} -w "$HOME" \\
  --api-key "${{ANKA_API_KEY:-}}"
"""

_DAEMON_COMMAND = f"exec bash {RUNTIME_SCRIPT_PATH} > {RUNTIME_LOG} 2>&1"

#: Boxes ``connect()`` has just seen running: (base URL, API key, id) ->
#: (time, box). Module-wide, because a provider object is built per call.
_recent: dict[tuple[str, str, str], tuple[float, dict]] = {}


class KookaboxError(RuntimeError):
    """An error body from the KookaBox API."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"kookabox API {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


async def _http(api_key: str, base_url: str, method: str, path: str, *,
                params: dict | None = None, json: dict | None = None,
                content: bytes | None = None,
                timeout: float = 60.0) -> httpx.Response:
    """One HTTP call to the KookaBox API (kept separate so tests can stub it)."""
    headers = {"Authorization": f"Bearer {api_key}"}
    if content is not None:
        headers["Content-Type"] = "application/octet-stream"
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        return await client.request(method, path, params=params, json=json,
                                    content=content, headers=headers)


def _error(response: httpx.Response) -> KookaboxError:
    try:
        payload = response.json()
    except Exception:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        error = {}
    return KookaboxError(
        response.status_code, str(error.get("code") or "http_error"),
        str(error.get("message") or f"HTTP {response.status_code}"),
    )


async def _request(api_key: str, base_url: str, method: str, path: str, *,
                   params: dict | None = None, json: dict | None = None,
                   content: bytes | None = None, timeout: float = 60.0) -> httpx.Response:
    """One API call, repeated while the account is over its calls per minute."""
    for attempt in range(1, RATE_LIMIT_TRIES + 1):
        response = await _http(api_key, base_url, method, path, params=params,
                               json=json, content=content, timeout=timeout)
        if response.status_code != 429 or attempt == RATE_LIMIT_TRIES:
            break
        try:
            wait = float(response.headers.get("Retry-After") or 1)
        except ValueError:
            wait = 1.0
        if wait > RATE_LIMIT_MAX_WAIT:
            break
        await asyncio.sleep(max(0.0, wait))
    if response.status_code >= 400:
        raise _error(response)
    return response


def _is_reserved(name: str) -> bool:
    """Variables KookaBox does not take; commands export them instead."""
    return name in ("HOME", "PATH") or name.startswith("KOOKA_")


class KookaboxSandbox(SandboxHandle):
    def __init__(self, box: dict, *, api_key: str, base_url: str) -> None:
        self._id = str(box.get("id") or "")
        self._api_key = api_key
        self._base_url = base_url
        self._image = box.get("image")
        self._url_template = str(box.get("preview_url_template") or "")
        self._preview_key = str(box.get("preview_key") or "")
        self.capabilities = _capabilities(box.get("isolation"))

    @property
    def sandbox_id(self) -> str:
        return self._id

    @property
    def template(self) -> str | None:
        return self._image

    @property
    def agent_url(self) -> str | None:
        return self.url_for(AGENT_PORT)

    @property
    def traffic_headers(self) -> dict[str, str]:
        # Without the second header a browser that comes through the portal
        # first gets KookaBox's page saying who made the app.
        headers = {"X-Kookabox-Skip-Warning": "1"}
        if self._preview_key:
            headers["X-Kookabox-Key"] = self._preview_key
        return headers

    def url_for(self, port: int) -> str | None:
        if not self._url_template:
            return None
        return self._url_template.replace("{port}", str(port)).rstrip("/")

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Every port has a URL already; there is nothing to publish."""
        url = self.url_for(port)
        if url is None:
            raise RuntimeError(f"kookabox returned no preview URL for {self._id}")
        return url

    async def _call(self, method: str, path: str = "", **kwargs) -> httpx.Response:
        return await _request(self._api_key, self._base_url, method,
                              f"/v1/boxes/{self._id}{path}", **kwargs)

    async def wait_ready(self, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        last_error = ""
        while (left := deadline - time.monotonic()) > 0:
            # The loop runs in the box: polling from here would use up the
            # account's API calls.
            seconds = max(1, min(int(left), 45))
            try:
                result = await self.run(
                    f"for i in $(seq {seconds}); do "
                    f"curl -fs -m 5 localhost:{AGENT_PORT}/api/v1/health >/dev/null && exit 0; "
                    "sleep 1; done; exit 1", timeout=seconds + 10)
                if result.ok:
                    return
                last_error = f"exit={result.exit_code} stderr={result.stderr.strip()[:200]}"
            except KookaboxError as exc:
                if exc.status == 404:
                    raise
                last_error = str(exc)
                await asyncio.sleep(1)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        return await self._run(cmd, timeout=timeout, cwd=cwd, envs=envs)

    async def _run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                   envs: dict[str, str] | None = None,
                   user: str | None = None) -> CommandResult:
        exports = {name: str(value) for name, value in (envs or {}).items()
                   if _is_reserved(name)}
        exports |= {"HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        prefix = " ".join(f"{name}={shlex.quote(value)}" for name, value in exports.items())
        limit = max(1, min(int(timeout), MAX_EXEC_SECONDS))
        body: dict = {"command": f"export {prefix}\n{cmd}", "cwd": cwd or AGENT_HOME,
                      "timeout_seconds": limit}
        env = {name: str(value) for name, value in (envs or {}).items()
               if not _is_reserved(name)}
        if env:
            body["env"] = env
        if user:
            body["user"] = user
        data = (await self._call("POST", "/exec", json=body, timeout=limit + 60.0)).json()
        # A command that ran out of time ends with exit code 124.
        return CommandResult(int(data.get("exit_code", 1)), str(data.get("stdout") or ""),
                             str(data.get("stderr") or ""))

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        await self._call("PUT", "/files", params={"path": path}, content=payload, timeout=120.0)

    async def files_read(self, path: str) -> str:
        try:
            response = await self._call("GET", "/files", params={"path": path}, timeout=120.0)
        except KookaboxError as exc:
            if exc.status != 404:
                raise
            await self._call("GET")  # the same answer for a missing box: raises then
            raise FileNotFoundError(path) from exc
        return response.content.decode("utf-8", "replace")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        body: dict = {
            "command": f"exec bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1",
            "cwd": AGENT_HOME,
        }
        env = {name: str(value) for name, value in (envs or {}).items()
               if not _is_reserved(name)}
        if env:
            body["env"] = env
        await self._call("POST", "/programs", json=body)

    async def ensure_runtime(self) -> None:
        """Start ``anka serve`` again if the box came back without its processes."""
        programs = (await self._call("GET", "/programs")).json().get("data") or []
        if any(p.get("status") == "running" and p.get("command") == _DAEMON_COMMAND
               for p in programs):
            return
        await self.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH, log_path=RUNTIME_LOG)

    async def pause(self) -> None:
        self.forget()
        box = (await self._call("POST", "/pause", timeout=180.0)).json()
        if not box.get("programs_saved"):
            logger.warning("kookabox: box %s is paused, but its server had no room to save its "
                           "processes: it still counts as running", self._id)

    async def kill(self) -> None:
        self.forget()
        try:
            await self._call("DELETE")
        except KookaboxError as exc:
            if exc.status != 404:
                raise

    def forget(self) -> None:
        _recent.pop((self._base_url, self._api_key, self._id), None)


def _capabilities(isolation: str | None) -> frozenset[str]:
    """A Light box has no ``sudo``; everything else is the same."""
    return SPEC.capabilities - {"shell_sudo"} if isolation == "gvisor" else SPEC.capabilities


class KookaboxSandboxProvider:
    kind = SPEC.kind

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()
        self.capabilities = _capabilities(self._isolation)

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def _isolation(self) -> str:
        return "gvisor" if self.settings.get("isolation") == "gvisor" else "microvm"

    @property
    def _api_key(self) -> str:
        return (self.settings.get("api_key") or "").strip()

    @property
    def _base_url(self) -> str:
        return ((self.settings.get("base_url") or "").strip() or DEFAULT_BASE_URL).rstrip("/")

    def default_template(self) -> str:
        return (self.settings.get("image") or "").strip() or SPEC.default_template

    def _handle(self, box: dict) -> KookaboxSandbox:
        return KookaboxSandbox(box, api_key=self._api_key, base_url=self._base_url)

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        return (await _request(self._api_key, self._base_url, method, path, **kwargs)).json()

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> KookaboxSandbox:
        body: dict = {
            "name": f"{OWNED_NAME_PREFIX}{uuid.uuid4().hex[:8]}",
            "metadata": owner_metadata(self._instance_id),
            "image": template or self.default_template(),
            "isolation": self._isolation,
            "resources": {
                "cpu": int(vcpu if vcpu is not None else self.settings.get("vcpu") or 1),
                "memory_mb": int(ram_mb if ram_mb is not None
                                 else self.settings.get("ram_mb") or 1024),
                "disk_mb": int(self.settings.get("disk_mb") or 2048),
            },
            "sleep_after_seconds": SLEEP_AFTER_SECONDS,
            "private_previews": True,
        }
        secrets = {name: str(value) for name, value in envs.items()
                   if not _is_reserved(name)}
        if secrets:
            body["secrets"] = secrets
        handle = self._handle(await self._call("POST", "/v1/boxes", json=body, timeout=180.0))
        try:
            # A Light box refuses chown even to root, so there the directory
            # stays root's and everybody may write in it.
            prepared = await handle._run(
                f"mkdir -p {AGENT_HOME} && "
                f"{{ chown sandbox:sandbox {AGENT_HOME} 2>/dev/null || chmod 777 {AGENT_HOME}; }}",
                cwd="/", user="root")
            if not prepared.ok:
                raise RuntimeError(f"kookabox: could not create {AGENT_HOME}: "
                                   f"{prepared.stderr.strip()[:300]}")
            if config_toml is not None:
                await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml",
                                         config_toml)
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG)
            return handle
        except BaseException:
            # The caller never got the handle, so delete the box here instead
            # of leaving it for the orphan sweep.
            try:
                await handle.kill()
            except Exception as exc:  # best effort
                logger.warning("kookabox: cleanup of %s failed: %r", handle.sandbox_id, exc)
            raise

    async def connect(self, sandbox_id: str, *, timeout: float) -> KookaboxSandbox:
        key = (self._base_url, self._api_key, sandbox_id)
        seen = _recent.get(key)
        if seen and time.monotonic() - seen[0] < RECENT_SECONDS:
            return self._handle(seen[1])
        deadline = time.monotonic() + max(1.0, timeout)
        box = await self._call("GET", f"/v1/boxes/{sandbox_id}")
        while (status := box.get("status")) != "running":
            if status in ("paused", "sleeping", "stopped"):
                box = await self._call("POST", f"/v1/boxes/{sandbox_id}/start",
                                       timeout=max(1.0, deadline - time.monotonic()))
            elif status == "unreachable":  # its server does not answer right now
                await asyncio.sleep(2)
                box = await self._call("GET", f"/v1/boxes/{sandbox_id}")
            else:
                raise RuntimeError(f"kookabox box {sandbox_id} is {status or 'unknown'}")
            if box.get("status") != "running" and time.monotonic() >= deadline:
                raise TimeoutError(f"kookabox box {sandbox_id} not running after {timeout}s")
        handle = self._handle(box)
        await handle.ensure_runtime()
        now = time.monotonic()
        for old in [k for k, (at, _) in _recent.items() if now - at >= RECENT_SECONDS]:
            _recent.pop(old, None)
        _recent[key] = (now, box)
        return handle

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Count as use, so the box does not fall asleep during a turn.

        A box has no lifetime; what could end a long turn is its sleep after
        an hour without use, while the agent waits on a model call. Running a
        command starts that hour again.
        """
        await self._call("POST", f"/v1/boxes/{sandbox_id}/exec",
                         json={"command": "true", "cwd": "/", "timeout_seconds": 30})

    async def kill_id(self, sandbox_id: str) -> bool:
        await self._handle({"id": sandbox_id}).kill()
        return True

    async def ping(self) -> str:
        boxes = (await self._call("GET", "/v1/boxes")).get("data") or []
        return f"{len(boxes)} box(es) in the account"

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        if not self._instance_id:
            return []
        cutoff = time.time() - min_age
        # The list has every box of the account, also the user's own ones and
        # another control plane's, which must never be swept.
        return [
            str(box["id"])
            for box in (await self._call("GET", "/v1/boxes")).get("data") or []
            if box.get("id") and box["id"] not in referenced
            and str(box.get("name") or "").startswith(OWNED_NAME_PREFIX)
            and is_owner(box.get("metadata"), self._instance_id)
            and box.get("created_at") and box["created_at"] <= cutoff
        ]

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        killed = 0
        for sandbox_id in sandbox_ids:
            try:
                if await self.kill_id(sandbox_id):
                    killed += 1
            except Exception as exc:
                logger.warning("kookabox: deleting orphan %s failed: %r", sandbox_id, exc)
        return killed
