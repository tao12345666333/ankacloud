"""Daytona implementation of the SandboxProvider protocol.

Daytona (``https://api.daytona.com``, ``Authorization: Bearer dtn_...``) runs
one microVM per sandbox. The control plane API handles lifecycle, files,
ports and preview URLs; commands, file contents and process logs go through
the sandbox's toolbox proxy (``toolbox_proxy_url`` from the sandbox record,
``<toolbox>/<sandbox-id>/...``). Verified against the live API:

- the sandbox runs as ``root`` with home ``/root``; the agent layout assumes
  ``/home/user``, so ``create`` makes that directory and every command this
  adapter runs pins ``HOME=/home/user`` and ``XDG_CONFIG_HOME=/home/user/.config``
  (the default image ships git, curl and python3; ankaloop is installed with uv
  by the same runtime script the other providers use).
- a sandbox is ephemeral unless created with ``persistent=true``; only a
  persistent Linux sandbox can pause and resume. Pause keeps memory, files and
  running processes (verified: a background ``http.server`` survived
  pause/resume), and the API answers a toolbox request on a paused sandbox by
  resuming it when ``wake_on_request`` is set. A ``stopped`` sandbox
  cold-boots on ``POST /start``: the disk stays, but processes and memory are
  gone (``anka serve`` has to be started again; the runtime script re-reads
  the environment saved in ``.ankacloud-runtime.env``). ``connect()``
  resumes/starts and waits explicitly before returning the handle.
- exec is ``POST <toolbox>/<id>/processes?waitMs=...&logs=text`` with
  ``shellCommand`` / ``timeoutMs`` / ``cwd`` / ``env``; a process that is still
  running after the create hold is awaited through
  ``GET .../processes/{pid}/wait`` and read back with
  ``GET .../processes/{pid}/logs?encoding=text``. A process killed by its own
  deadline ends with ``reason=timed_out`` and no exit code; it is reported as
  exit code 124 (the convention other providers here use).
- files are ``POST .../files/upload?path=...`` (multipart, creates parent
  directories) and ``GET .../files/download?path=...`` (a missing path answers
  404 ``FILE_NOT_FOUND``). The API key authenticates the toolbox proxy too.
- a port is published with ``PUT /sandboxes/{id}/ports/{port}``
  ``{"public": true}``; the returned URL (``<scheme>://<port>-<uuid>.<domain>/``)
  stays the same across pause/resume and needs no credential. That is the
  same tradeoff Tensorlake makes: the agent API is still protected by its
  ``ANKA_API_KEY``, and ports exposed through ``/portal/`` are public too.
  The preview proxy drops the ``Authorization`` header, so agent requests
  also carry the key as ``X-API-Key`` (``api_key_headers``), which ankaloop's
  server accepts as well.
- the lifetime is a wall-clock ``timeout_seconds`` with ``on_timeout=pause``
  (persistent Linux sandboxes default to 300 s); ``set_timeout()`` patches the
  lifecycle policy to push it out again while a turn runs.
- every sandbox carries the ``ankacloud=1`` label and this control plane's
  instance id (``ankacloud_instance``); orphan cleanup only considers
  ``ankacloud-*`` sandboxes tagged with this instance, so the user's own
  sandboxes and another control plane's sandboxes in the same account are
  left alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import shlex
import time
import uuid
from datetime import datetime

import httpx

from ..instance import is_owner, owner_metadata
from .base import CommandResult, SandboxHandle
from .catalog import DAYTONA as SPEC

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.daytona.com"
AGENT_HOME = "/home/user"
AGENT_PORT = 8080
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"
#: The daemon's environment, kept on the sandbox disk so a cold start (stop ->
#: start, which discards processes and memory) can start ``anka serve`` again.
RUNTIME_ENV_PATH = "/home/user/.ankacloud-runtime.env"

#: Longest lifetime a sandbox may have (the organization's timeout ceiling).
MAX_TIMEOUT_SECONDS = 86400
#: How long create may wait for a queued/pending sandbox to reach running.
CREATE_WAIT_SECONDS = 300
#: One process wait round (the toolbox long-polls at most this long).
WAIT_ROUND_SECONDS = 30.0
#: Extra time allowed past a command's own timeout for the server to settle it.
EXEC_GRACE_SECONDS = 60.0
#: Prefix of names this control plane gives its sandboxes, and the label that
#: marks them; the orphan sweep ignores everything else in the project.
OWNED_NAME_PREFIX = "ankacloud-"
OWNED_LABEL = {"ankacloud": "1"}

RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
export XDG_CONFIG_HOME="$HOME/.config"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
if [ -f {RUNTIME_ENV_PATH} ]; then
  set -a
  . {RUNTIME_ENV_PATH}
  set +a
fi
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

_SIGNAL_NUMBERS = {"SIGINT": 2, "SIGKILL": 9, "SIGTERM": 15}
_TERMINAL_PROCESS_STATES = ("terminal",)


class DaytonaError(RuntimeError):
    """An error body from the Daytona API or toolbox."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"daytona API {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


async def _http(api_key: str, base_url: str, method: str, path: str, *,
                params: dict | None = None, json: dict | None = None,
                content: bytes | str | None = None,
                files: dict | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 60.0) -> httpx.Response:
    """One HTTP call to Daytona (kept separate so tests can stub it)."""
    merged = {"Authorization": f"Bearer {api_key}"}
    if headers:
        merged.update(headers)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        return await client.request(method, path, params=params, json=json,
                                    content=content, files=files, headers=merged)


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    try:
        payload = response.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get("code") or "http_error")
    message = str(payload.get("message") or response.text or f"HTTP {response.status_code}")
    raise DaytonaError(response.status_code, code, message)


async def _json_request(api_key: str, base_url: str, method: str, path: str, *,
                        params: dict | None = None, body: dict | None = None,
                        timeout: float = 60.0) -> dict:
    response = await _http(api_key, base_url, method, path, params=params,
                           json=body, timeout=timeout)
    _raise_for_status(response)
    if response.status_code == 204 or not response.content:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {}


def _timestamp(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _toolbox_base(data: dict) -> str:
    return str(data.get("toolbox_proxy_url") or "").rstrip("/")


def _lifecycle(timeout: float) -> dict:
    return {
        "timeout_seconds": max(60, min(int(timeout), MAX_TIMEOUT_SECONDS)),
        "on_timeout": "pause",
        "wake_on_request": True,
    }


class DaytonaSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, sandbox_id: str, *, api_key: str, base_url: str,
                 toolbox_url: str, template: str | None = None) -> None:
        self._sandbox_id = sandbox_id
        self._api_key = api_key
        self._base_url = base_url
        self._toolbox_url = toolbox_url.rstrip("/")
        self._template = template
        self._agent_url: str | None = None
        self._urls: dict[int, str] = {}
        # Every non-E2B provider installs and starts ankaloop at create time.
        self.used_bootstrap = True

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._sandbox_id

    @property
    def template(self) -> str | None:
        return self._template

    @property
    def agent_url(self) -> str | None:
        return self._agent_url

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        self._agent_url = value

    def url_for(self, port: int) -> str | None:
        return self._urls.get(int(port))

    def api_key_headers(self, api_key: str) -> dict[str, str]:
        # Daytona's preview proxy forwards X-API-Key but drops Authorization,
        # so the agent credential travels in the header the server also reads.
        return {"X-API-Key": api_key}

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Publish ``port`` publicly (idempotent: the same URL comes back)."""
        port = int(port)
        data = await _json_request(
            self._api_key, self._base_url, "PUT",
            f"/sandboxes/{self._sandbox_id}/ports/{port}",
            body={"public": True}, timeout=60.0,
        )
        url = str(data.get("url") or "").rstrip("/")
        if not url:
            raise RuntimeError(f"daytona did not return a URL for port {port}")
        self._urls[port] = url
        if port == AGENT_PORT:
            self._agent_url = url
        return url

    async def wait_ready(self, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            try:
                result = await self.run("curl -fs -m 5 localhost:8080/api/v1/health",
                                        timeout=20)
                if result.ok:
                    return
                last_error = f"exit={result.exit_code} stderr={result.stderr.strip()[:200]}"
            except Exception as exc:  # transport, or a sandbox that is still booting
                last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def _toolbox(self, method: str, path: str, *, params: dict | None = None,
                       body: dict | None = None, timeout: float = 60.0) -> dict:
        data = await _json_request(
            self._api_key, self._toolbox_url, method,
            f"/{self._sandbox_id}/{path.lstrip('/')}", params=params, body=body,
            timeout=timeout,
        )
        return data

    async def _process_logs(self, process_id: str, initial: dict | None = None) -> tuple[str, str]:
        """Collect every log frame of a finished process (paged)."""
        frames: list[dict] = []
        inline = initial.get("logs") if isinstance(initial, dict) else None
        if isinstance(inline, dict) and inline.get("eof"):
            frames = [f for f in inline.get("frames") or [] if isinstance(f, dict)]
        else:
            cursor: str | None = None
            seen: set[str] = set()
            while True:
                params: dict = {"encoding": "text", "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                page = await self._toolbox(
                    "GET", f"processes/{process_id}/logs", params=params, timeout=60.0,
                )
                frames.extend(f for f in page.get("frames") or [] if isinstance(f, dict))
                if page.get("eof"):
                    break
                cursor = page.get("nextCursor")
                if not cursor or cursor in seen or not page.get("frames"):
                    break
                seen.add(cursor)
        stdout = "".join(str(f.get("data") or "") for f in frames
                         if f.get("channel") in ("stdout", "pty"))
        stderr = "".join(str(f.get("data") or "") for f in frames
                         if f.get("channel") == "stderr")
        return stdout, stderr

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        env = {**(envs or {}), "HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        limit = max(1.0, float(timeout))
        body = {
            "shellCommand": cmd,
            "timeoutMs": int(limit * 1000),
            "cwd": cwd or AGENT_HOME,
            "env": env,
        }
        deadline = time.monotonic() + limit + EXEC_GRACE_SECONDS
        wait_s = min(limit, WAIT_ROUND_SECONDS)
        try:
            record = await self._toolbox(
                "POST", "processes",
                params={"waitMs": int(wait_s * 1000), "logs": "text"},
                body=body, timeout=wait_s + WAIT_ROUND_SECONDS,
            )
        except DaytonaError:
            raise
        except Exception as exc:
            raise RuntimeError(f"daytona exec failed: {type(exc).__name__}: {exc}") from exc
        process_id = str(record.get("id") or "")
        if not process_id:
            raise RuntimeError(f"daytona exec returned no process id: {record!r}")

        exit_code: int | None = record.get("exitCode")
        reason = str(record.get("reason") or "")
        signal = str(record.get("signal") or "")
        terminal = str(record.get("state") or "").lower() in _TERMINAL_PROCESS_STATES
        while not terminal:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            round_s = min(remaining, WAIT_ROUND_SECONDS)
            try:
                wait = await self._toolbox(
                    "GET", f"processes/{process_id}/wait",
                    params={"timeoutMs": int(round_s * 1000)},
                    timeout=round_s + WAIT_ROUND_SECONDS,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"daytona exec wait failed: {type(exc).__name__}: {exc}") from exc
            reason = str(wait.get("reason") or "")
            signal = str(wait.get("signal") or "")
            if wait.get("exitCode") is not None:
                exit_code = int(wait["exitCode"])
                terminal = True
                break
            if reason and reason != "timed_out":
                terminal = True
                break
            if reason == "timed_out" and signal:
                # The process's own execution timeout, not an expired wait round.
                terminal = True
                break
            # The long-poll round expired; the record tells whether the process
            # itself ended (its own deadline) or is still running.
            current = await self._toolbox("GET", f"processes/{process_id}", timeout=60.0)
            if str(current.get("state") or "").lower() in _TERMINAL_PROCESS_STATES:
                exit_code = current.get("exitCode")
                reason = str(current.get("reason") or "")
                signal = str(current.get("signal") or "")
                terminal = True
                break
        if exit_code is None:
            if reason == "timed_out" or (not terminal and time.monotonic() >= deadline):
                exit_code = 124
            elif signal:
                name = signal.upper()
                if name not in _SIGNAL_NUMBERS:
                    name = f"SIG{name}"
                exit_code = 128 + _SIGNAL_NUMBERS.get(name, 1)
            else:
                exit_code = 1
        try:
            stdout, stderr = await self._process_logs(process_id, record)
        except Exception:
            stdout, stderr = "", ""
        return CommandResult(int(exit_code), stdout, stderr)

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        name = path.rsplit("/", 1)[-1] or "file"
        response = await _http(
            self._api_key, self._toolbox_url, "POST",
            f"/{self._sandbox_id}/files/upload", params={"path": path},
            files={"file": (name, payload)}, timeout=120.0,
        )
        _raise_for_status(response)

    async def files_read(self, path: str) -> str:
        response = await _http(
            self._api_key, self._toolbox_url, "GET",
            f"/{self._sandbox_id}/files/download", params={"path": path},
            timeout=120.0,
        )
        if response.status_code == 404:
            raise FileNotFoundError(path)
        _raise_for_status(response)
        return response.content.decode("utf-8", "replace")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        if envs is not None:
            # Keep the daemon's environment on disk: a cold start from
            # ``stopped`` discards the process (and its env), so connect()
            # starts the script again and it re-reads this file.
            env_file = "".join(
                f"{key}={shlex.quote(str(value))}\n" for key, value in sorted(envs.items())
            )
            await self.files_write(RUNTIME_ENV_PATH, env_file)
            await self.run(f"chmod 600 {shlex.quote(RUNTIME_ENV_PATH)}",
                           timeout=30, cwd=AGENT_HOME)
        # Detach the daemon's streams so the exec shell returns; a paused
        # sandbox keeps the process running (verified).
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60, cwd=AGENT_HOME, envs=envs,
        )

    async def pause(self) -> None:
        await _json_request(
            self._api_key, self._base_url, "POST",
            f"/sandboxes/{self._sandbox_id}/pause", timeout=60.0,
        )
        deadline = time.monotonic() + 120
        while True:
            data = await _json_request(
                self._api_key, self._base_url, "GET",
                f"/sandboxes/{self._sandbox_id}", timeout=30.0,
            )
            status = str(data.get("status") or "").lower()
            if status == "paused":
                return
            if status in ("failed", "lost", "deleted", "deleting"):
                raise RuntimeError(f"daytona sandbox {self._sandbox_id} is {status}")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"daytona sandbox {self._sandbox_id} did not pause "
                    f"(status={status or 'unknown'})"
                )
            await asyncio.sleep(0.5)

    async def kill(self) -> None:
        response = await _http(
            self._api_key, self._base_url, "DELETE",
            f"/sandboxes/{self._sandbox_id}", timeout=60.0,
        )
        if response.status_code in (404, 409):
            return
        _raise_for_status(response)


class DaytonaSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def _api_key(self) -> str:
        return (self.settings.get("api_key") or "").strip()

    @property
    def _base_url(self) -> str:
        return ((self.settings.get("base_url") or "").strip()
                or DEFAULT_BASE_URL).rstrip("/")

    def default_template(self) -> str | None:
        return (self.settings.get("image") or "").strip() or None

    def _size(self, vcpu: int | None, ram_mb: int | None) -> tuple[float, int]:
        """(CPU cores, RAM MiB): Daytona sizes in cores, 1 core = 2 vCPU.

        Plan limits are enforced by the API (create fails with its message),
        so the requested size is passed through rather than silently capped.
        """
        cpus = int(self.settings.get("vcpu") or 2) if vcpu is None else int(vcpu)
        mem = int(self.settings.get("ram_mb") or 2048) if ram_mb is None else int(ram_mb)
        cores = math.ceil(max(0.5, cpus / 2) * 2) / 2
        return cores, max(1, mem)

    def _handle(self, data: dict | str, template: str | None) -> DaytonaSandbox:
        if isinstance(data, str):
            sandbox_id, toolbox = data, ""
        else:
            sandbox_id = str(data.get("id") or "")
            toolbox = _toolbox_base(data)
            if template is None:
                image = data.get("image")
                if isinstance(image, dict):
                    template = image.get("name")
        if not toolbox and not isinstance(data, str):
            toolbox = f"{self._base_url}/toolbox"
        return DaytonaSandbox(
            sandbox_id, api_key=self._api_key, base_url=self._base_url,
            toolbox_url=toolbox or f"{self._base_url}/toolbox", template=template,
        )

    async def connect(self, sandbox_id: str, *, timeout: float) -> DaytonaSandbox:
        deadline = time.monotonic() + max(1.0, timeout)
        resume_sent = False
        start_sent = False
        while True:
            data = await _json_request(
                self._api_key, self._base_url, "GET", f"/sandboxes/{sandbox_id}",
                timeout=30.0,
            )
            status = str(data.get("status") or "").lower()
            if status == "running":
                handle = self._handle(data, None)
                if start_sent:
                    # A stop -> start cold-boots from disk: files stay, but
                    # processes and memory are gone, so ``anka serve`` has to
                    # be started again (the runtime script re-reads the env
                    # file written at create time).
                    await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                              log_path=RUNTIME_LOG)
                return handle
            if status in ("deleted", "deleting", "failed", "lost"):
                error = data.get("error")
                detail = error.get("message") if isinstance(error, dict) else error
                raise RuntimeError(
                    f"daytona sandbox {sandbox_id} is {status} ({detail!r})"
                )
            if status in ("paused", "pausing") and not resume_sent:
                await _json_request(
                    self._api_key, self._base_url, "POST",
                    f"/sandboxes/{sandbox_id}/resume", body={}, timeout=60.0,
                )
                resume_sent = True
            elif status == "stopped" and not start_sent:
                await _json_request(
                    self._api_key, self._base_url, "POST",
                    f"/sandboxes/{sandbox_id}/start", body={}, timeout=60.0,
                )
                start_sent = True
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"daytona sandbox {sandbox_id} not running after {timeout}s "
                    f"(status={status or 'unknown'})"
                )
            await asyncio.sleep(1.0)

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> DaytonaSandbox:
        requested_image = template if template is not None else self.default_template()
        cores, mem = self._size(vcpu, ram_mb)
        body: dict = {
            "name": f"{OWNED_NAME_PREFIX}{uuid.uuid4().hex[:8]}",
            "persistent": True,
            "cpu": cores,
            "cores_max": cores,
            "memory_mib": mem,
            "memory_max_mib": mem,
            "labels": owner_metadata(self._instance_id),
            "lifecycle_policy": _lifecycle(timeout),
            "wait_seconds": 0,
            "idempotency_key": str(uuid.uuid4()),
        }
        if envs:
            body["env"] = dict(envs)
        if requested_image:
            body["image"] = requested_image
        data = await _json_request(
            self._api_key, self._base_url, "POST", "/sandboxes",
            body=body, timeout=120.0,
        )
        sandbox_id = str(data.get("id") or "")
        if not sandbox_id:
            raise RuntimeError(f"daytona create returned no sandbox id: {data!r}")
        try:
            if str(data.get("status") or "").lower() != "running":
                data = await self._wait_running(sandbox_id, timeout=CREATE_WAIT_SECONDS)
            handle = self._handle(data, requested_image)
            home = shlex.quote(AGENT_HOME)
            # The sandbox runs as root with home /root; create the agent
            # layout's /home/user before anything writes into it.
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
                    f"daytona: could not create {AGENT_HOME}: "
                    f"{prepared.stderr.strip()[:300]}"
                )
            if config_toml is not None:
                await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml",
                                         config_toml)
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG, envs=envs)
            return handle
        except Exception:
            # The caller never got the handle, so kill the sandbox here instead
            # of leaving it for the orphan sweep.
            try:
                await self.kill_id(sandbox_id)
            except Exception as exc:  # best effort
                logger.warning("daytona: cleanup of %s failed: %r", sandbox_id, exc)
            raise

    async def _wait_running(self, sandbox_id: str, *, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            data = await _json_request(
                self._api_key, self._base_url, "GET", f"/sandboxes/{sandbox_id}",
                timeout=30.0,
            )
            status = str(data.get("status") or "").lower()
            if status == "running":
                return data
            if status in ("failed", "lost", "deleted", "deleting"):
                raise RuntimeError(
                    f"daytona sandbox {sandbox_id} ended before running "
                    f"(status={status}, error={data.get('error')!r})"
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"daytona sandbox {sandbox_id} not running after {timeout}s "
                    f"(status={status or 'unknown'})"
                )
            await asyncio.sleep(0.5)

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Push the wall-clock lifetime out (restarts its countdown)."""
        await _json_request(
            self._api_key, self._base_url, "PATCH",
            f"/sandboxes/{sandbox_id}/lifecycle-policy",
            body=_lifecycle(timeout), timeout=60.0,
        )

    async def kill_id(self, sandbox_id: str) -> bool:
        response = await _http(
            self._api_key, self._base_url, "DELETE", f"/sandboxes/{sandbox_id}",
            timeout=60.0,
        )
        if response.status_code in (404, 409):
            return True
        _raise_for_status(response)
        return True

    async def ping(self) -> str:
        data = await _json_request(
            self._api_key, self._base_url, "GET", "/sandboxes/search",
            params={"limit": 1}, timeout=30.0,
        )
        return f"{int(data.get('total') or 0)} sandbox(es) in the account"

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        if not self._instance_id:
            return []
        cutoff = time.time() - min_age
        orphans: list[str] = []
        seen_orphans: set[str] = set()
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict = {"labels": json.dumps(OWNED_LABEL), "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await _json_request(
                self._api_key, self._base_url, "GET", "/sandboxes/search",
                params=params, timeout=60.0,
            )
            for sandbox in page.get("sandboxes") or []:
                if not isinstance(sandbox, dict):
                    continue
                sandbox_id = str(sandbox.get("id") or "")
                name = str(sandbox.get("name") or "")
                if not sandbox_id or not name.startswith(OWNED_NAME_PREFIX):
                    continue
                # Only sandboxes this control plane created: the account may
                # also hold the user's own sandboxes or another control plane's,
                # which must never be swept.
                if not is_owner(sandbox.get("labels"), self._instance_id):
                    continue
                if sandbox_id in referenced or sandbox_id in seen_orphans:
                    continue
                status = str(sandbox.get("status") or "").lower()
                if status in ("deleting", "deleted"):
                    continue
                created = _timestamp(sandbox.get("created_at"))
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
                logger.warning("daytona: terminating orphan %s failed: %r",
                               sandbox_id, exc)
        return killed
