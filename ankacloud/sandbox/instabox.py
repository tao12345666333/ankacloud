"""InstaBox implementation of the SandboxProvider protocol.

InstaBox (instabox.sh) runs one Firecracker microVM per machine and exposes a
single REST API (``https://api.instabox.sh``, ``X-API-Key``). Verified against
the live API (free plan, template ``agent-browser``):

- the login user is ``user`` (uid 1000, passwordless sudo) with home
  ``/data/home``; the agent layout assumes ``/home/user``, so ``create`` makes
  that directory owned by the guest user and every command this adapter runs
  pins ``HOME=/home/user`` and ``XDG_CONFIG_HOME=/home/user/.config``.
- lifecycle calls (create, suspend, resume, start, delete) answer ``202`` with
  an operation to poll (``GET /v1/operations/{id}?wait=25s``) and require an
  ``Idempotency-Key`` header; a delete also requires ``X-Confirm-Delete`` with
  the machine ID.
- a suspended machine keeps its memory and processes (verified: a background
  ``http.server`` and ``/proc/uptime`` survived suspend/resume), but a
  user-suspended machine rejects exec with ``409 machine_not_running``, so
  ``connect()`` resumes it first. A machine that paused itself on idle wakes
  automatically when a command or file call arrives. A ``stopped`` machine
  cold-boots on ``POST /start``: files stay, but running processes end, so
  ``anka serve`` has to be started again (from the environment kept in
  ``.ankacloud-runtime.env`` on the machine).
- exec runs ``bash -lc`` as ``user`` in ``/data/home`` by default, caps
  ``timeoutSeconds`` at 600, and reports a timed-out command as exit code 124.
- the files API accepts absolute paths and ``parents=true`` and can write
  ``/home/user`` directly.
- publishing a port is ``POST /v1/machines/{id}/ports``; the returned URL
  (``https://<port>-<machine id without m_>.instabox.tech``) stays the same
  across suspend/resume. A public port wakes an idle-paused machine.
- there is no lifetime timeout (InstaBox retired it in 2026-10). The adapter
  sets ``deleteAfterSeconds`` to one day as a backstop for a lost control-plane
  row, and ``set_timeout()`` renews an activity lease so an idle auto-pause
  cannot stop a silent LLM call during a long turn.
- orphan cleanup only considers machines named ``ankacloud-*`` whose metadata
  carries this control plane's instance id: the account may also hold the
  user's own machines or another control plane's sandboxes (and legacy
  untagged machines), which must never be swept.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid
from datetime import datetime

import httpx

from ..instance import is_owner, owner_metadata
from .base import CommandResult, SandboxHandle
from .catalog import INSTABOX as SPEC

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.instabox.sh"
AGENT_HOME = "/home/user"
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"
#: The daemon's environment, kept on the machine so a cold start (stop ->
#: start, which ends running processes) can start ``anka serve`` again.
RUNTIME_ENV_PATH = "/home/user/.ankacloud-runtime.env"

#: InstaBox caps one foreground exec at 10 minutes (background jobs have no limit).
MAX_EXEC_SECONDS = 600
#: Backstop deadline for a lost control-plane row (deleteAfterSeconds max 86400).
MACHINE_DELETE_AFTER_SECONDS = 86400
#: Activity lease renewed by set_timeout() while a turn runs.
TURN_LEASE_ID = "ankacloud-turn"
#: Prefix of names this control plane gives its machines; the orphan sweep
#: ignores anything else in the account.
OWNED_NAME_PREFIX = "ankacloud-"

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


class InstaboxError(RuntimeError):
    """An error body from the InstaBox API."""

    def __init__(self, status: int, code: str, message: str, *,
                 operation_id: str | None = None, retryable: bool = False,
                 retry_after: float | None = None) -> None:
        super().__init__(f"instabox API {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.operation_id = operation_id
        self.retryable = retryable
        self.retry_after = retry_after


async def _http(api_key: str, base_url: str, method: str, path: str, *,
                params: dict | None = None, json: dict | None = None,
                content: bytes | str | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 60.0) -> httpx.Response:
    """One HTTP call to the InstaBox API (kept separate so tests can stub it)."""
    merged = {"X-API-Key": api_key}
    if headers:
        merged.update(headers)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        return await client.request(method, path, params=params, json=json,
                                    content=content, headers=merged)


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    try:
        payload = response.json()
    except Exception:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else {}
    if not isinstance(error, dict):
        error = {}
    code = str(error.get("code") or "http_error")
    message = str(error.get("message") or response.text or f"HTTP {response.status_code}")
    raise InstaboxError(
        response.status_code, code, message,
        operation_id=error.get("operationId"),
        retryable=bool(error.get("retryable")),
        retry_after=error.get("retryAfterSeconds"),
    )


async def _json_request(api_key: str, base_url: str, method: str, path: str, *,
                        params: dict | None = None, body: dict | None = None,
                        headers: dict[str, str] | None = None,
                        timeout: float = 60.0) -> dict:
    response = await _http(api_key, base_url, method, path, params=params,
                           json=body, headers=headers, timeout=timeout)
    _raise_for_status(response)
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


def _idempotency_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    if extra:
        headers.update(extra)
    return headers


async def _wait_operation(api_key: str, base_url: str, operation_id: str, *,
                          timeout: float = 600.0) -> dict:
    """Poll an operation until it ends, or raise with its error code."""
    deadline = time.monotonic() + timeout
    while True:
        operation = await _json_request(
            api_key, base_url, "GET", f"/v1/operations/{operation_id}",
            params={"wait": "25s"}, timeout=45.0,
        )
        state = str(operation.get("state") or "").lower()
        if state == "succeeded":
            return operation
        if state == "failed":
            error = operation.get("error") or {}
            if not isinstance(error, dict):
                error = {}
            raise InstaboxError(
                409, str(error.get("code") or "operation_failed"),
                str(error.get("message") or f"instabox operation {operation_id} failed"),
                operation_id=operation_id,
                retryable=bool(error.get("retryable")),
                retry_after=error.get("retryAfterSeconds"),
            )
        if time.monotonic() >= deadline:
            raise TimeoutError(f"instabox operation {operation_id} not finished after {timeout}s")
        await asyncio.sleep(0.5)


def _created_timestamp(machine: dict) -> float | None:
    raw = machine.get("createdAt")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class InstaboxSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, sandbox_id: str, *, api_key: str, base_url: str,
                 template: str | None = None) -> None:
        self._sandbox_id = sandbox_id
        self._api_key = api_key
        self._base_url = base_url
        self._template = template
        self._agent_url: str | None = None
        self._urls: dict[int, str] = {}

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
        return self._urls.get(port)

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Publish ``port`` (idempotent: an existing port returns the same URL)."""
        response = await _json_request(
            self._api_key, self._base_url, "POST",
            f"/v1/machines/{self._sandbox_id}/ports", body={"port": port},
        )
        url = str(response.get("url") or "")
        if not url:
            raise RuntimeError(f"instabox did not return a URL for port {port}")
        self._urls[port] = url
        if port == 8080:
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
            except Exception as exc:  # transport, or a machine that is still booting
                last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        # The agent layout and the config the control plane writes both live
        # under /home/user, while InstaBox's login user defaults to /data/home.
        env = {**(envs or {}), "HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        limit = max(1, min(int(timeout), MAX_EXEC_SECONDS))
        body = {"cmd": cmd, "timeoutSeconds": limit, "cwd": cwd or AGENT_HOME, "envs": env}
        try:
            response = await _http(
                self._api_key, self._base_url, "POST",
                f"/v1/machines/{self._sandbox_id}/exec",
                json=body, timeout=float(limit + 60),
            )
        except Exception as exc:
            raise RuntimeError(f"instabox exec failed: {type(exc).__name__}: {exc}") from exc
        _raise_for_status(response)
        data = response.json()
        return CommandResult(int(data.get("exitCode", 1)),
                             str(data.get("stdout") or ""),
                             str(data.get("stderr") or ""))

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        response = await _http(
            self._api_key, self._base_url, "PUT", f"/v1/machines/{self._sandbox_id}/files",
            params={"path": path, "parents": "true"},
            content=payload,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120.0,
        )
        _raise_for_status(response)

    async def files_read(self, path: str) -> str:
        response = await _http(
            self._api_key, self._base_url, "GET",
            f"/v1/machines/{self._sandbox_id}/files/content",
            params={"path": path}, timeout=120.0,
        )
        if response.status_code == 404:
            raise FileNotFoundError(path)
        _raise_for_status(response)
        return response.content.decode("utf-8", "replace")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        if envs is not None:
            # Keep the daemon's environment on the machine: a cold start from
            # ``stopped`` ends the process, so connect() starts the script
            # again and it re-reads this file.
            env_file = "".join(
                f"{key}={shlex.quote(str(value))}\n" for key, value in sorted(envs.items())
            )
            await self.files_write(RUNTIME_ENV_PATH, env_file)
            await self.run(f"chmod 600 {shlex.quote(RUNTIME_ENV_PATH)}",
                           timeout=30, cwd=AGENT_HOME)
        # The exec stream ends when the command's stdio closes, so detach the
        # daemon's streams; a suspended machine keeps it running (verified).
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60, cwd=AGENT_HOME, envs=envs,
        )

    async def pause(self) -> None:
        operation = await _json_request(
            self._api_key, self._base_url, "POST",
            f"/v1/machines/{self._sandbox_id}/suspend",
            headers=_idempotency_headers(), timeout=60.0,
        )
        if operation.get("id"):
            await _wait_operation(self._api_key, self._base_url, operation["id"])

    async def kill(self) -> None:
        await self._delete()

    async def _delete(self) -> None:
        try:
            operation = await _json_request(
                self._api_key, self._base_url, "DELETE",
                f"/v1/machines/{self._sandbox_id}",
                headers=_idempotency_headers({"X-Confirm-Delete": self._sandbox_id}),
                timeout=60.0,
            )
        except InstaboxError as exc:
            if exc.status == 404:
                return
            raise
        if operation.get("id"):
            await _wait_operation(self._api_key, self._base_url, operation["id"])


class InstaboxSandboxProvider:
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

    def default_template(self) -> str:
        return (self.settings.get("template") or "").strip() or SPEC.default_template

    def _size(self, vcpu: int | None, ram_mb: int | None) -> tuple[int, int]:
        cpu = int(self.settings.get("vcpu") or 4) if vcpu is None else int(vcpu)
        mem = int(self.settings.get("ram_mb") or 8192) if ram_mb is None else int(ram_mb)
        return max(1, cpu), max(256, mem)

    def _handle(self, machine: dict | str, template: str | None) -> InstaboxSandbox:
        if isinstance(machine, str):
            sandbox_id = machine
        else:
            sandbox_id = str(machine.get("id") or "")
            if template is None:
                template = ((machine.get("template") or {}).get("id")
                            if isinstance(machine.get("template"), dict) else None)
        return InstaboxSandbox(sandbox_id, api_key=self._api_key,
                               base_url=self._base_url, template=template)

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> InstaboxSandbox:
        requested_template = template or self.default_template()
        template_id, template_version = requested_template, None
        if "@" in requested_template:
            template_id, _, template_version = requested_template.partition("@")
        cpu, mem = self._size(vcpu, ram_mb)
        body: dict = {
            "name": f"{OWNED_NAME_PREFIX}{uuid.uuid4().hex[:8]}",
            "templateId": template_id,
            "vcpus": cpu,
            "memMiB": mem,
            "vault": False,
            "deleteAfterSeconds": MACHINE_DELETE_AFTER_SECONDS,
            "metadata": owner_metadata(self._instance_id),
        }
        if template_version:
            body["templateVersion"] = template_version
        if envs:
            body["env"] = envs
        operation = await _json_request(
            self._api_key, self._base_url, "POST", "/v1/machines",
            body=body, headers=_idempotency_headers(), timeout=90.0,
        )
        machine_id = operation.get("machineId") or (operation.get("machine") or {}).get("id")
        if not machine_id:
            raise RuntimeError(f"instabox create returned no machine id: {operation!r}")
        try:
            if str(operation.get("state") or "").lower() != "succeeded" and operation.get("id"):
                operation = await _wait_operation(self._api_key, self._base_url,
                                                  operation["id"])
            machine = await _json_request(
                self._api_key, self._base_url, "GET", f"/v1/machines/{machine_id}",
            )
            handle = self._handle(machine, requested_template)
            guest_user = str(machine.get("guestUser") or "user")
            # The guest home is /data/home; create the agent layout's /home/user
            # owned by the login user before anything writes into it.
            prepared = await handle.run(
                f"sudo mkdir -p {shlex.quote(AGENT_HOME)} && "
                f"sudo chown {shlex.quote(guest_user)}:{shlex.quote(guest_user)} "
                f"{shlex.quote(AGENT_HOME)}",
                timeout=60, cwd="/",
            )
            if not prepared.ok:
                raise RuntimeError(
                    f"instabox: could not create {AGENT_HOME}: "
                    f"{prepared.stderr.strip()[:300]}"
                )
            if config_toml is not None:
                await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml",
                                         config_toml)
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG, envs=envs)
            return handle
        except Exception:
            # The caller never got the handle, so kill the machine here instead
            # of leaving it for the orphan sweep.
            try:
                await self.kill_id(machine_id)
            except Exception as exc:  # best effort
                logger.warning("instabox: cleanup of %s failed: %r", machine_id, exc)
            raise

    async def connect(self, sandbox_id: str, *, timeout: float) -> InstaboxSandbox:
        deadline = time.monotonic() + max(1.0, timeout)
        machine: dict = {}
        cold_started = False
        while True:
            machine = await _json_request(
                self._api_key, self._base_url, "GET", f"/v1/machines/{sandbox_id}",
            )
            state = str(machine.get("state") or "").lower()
            if state == "running":
                break
            operation_id = None
            if state == "suspended":
                op = await _json_request(
                    self._api_key, self._base_url, "POST",
                    f"/v1/machines/{sandbox_id}/resume",
                    headers=_idempotency_headers(), timeout=60.0,
                )
                operation_id = op.get("id")
            elif state == "stopped":
                op = await _json_request(
                    self._api_key, self._base_url, "POST",
                    f"/v1/machines/{sandbox_id}/start",
                    headers=_idempotency_headers(), timeout=60.0,
                )
                operation_id = op.get("id")
                cold_started = True
            elif state in ("creating", "starting", "resuming", "suspending", "stopping"):
                operation_id = machine.get("operationId")
                if not operation_id:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"instabox machine {sandbox_id} not running after {timeout}s")
                    await asyncio.sleep(1)
                    continue
            else:
                raise RuntimeError(f"instabox machine {sandbox_id} is {state or 'unknown'}")
            if operation_id:
                remaining = max(1.0, deadline - time.monotonic())
                await _wait_operation(self._api_key, self._base_url, operation_id,
                                      timeout=remaining)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"instabox machine {sandbox_id} not running after {timeout}s")
        handle = self._handle(machine, None)
        if cold_started:
            # stop -> start boots fresh: files stay, running processes end, so
            # ``anka serve`` has to be started again (the runtime script
            # re-reads the env file written at create time).
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG)
        return handle

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Renew the turn's activity lease so an idle auto-pause cannot fire.

        InstaBox has no lifetime timeout; what can stop a long turn is the
        30-minute idle auto-pause while the agent waits on a model call. The
        lease (30-3600 s) counts as activity for that check, and the reconciler
        renews it on every tick while a turn runs.
        """
        ttl = max(30, min(int(timeout), 3600))
        await _json_request(
            self._api_key, self._base_url, "PUT",
            f"/v1/machines/{sandbox_id}/activity-leases/{TURN_LEASE_ID}",
            body={"ttlSeconds": ttl}, timeout=60.0,
        )

    async def kill_id(self, sandbox_id: str) -> bool:
        handle = InstaboxSandbox(sandbox_id, api_key=self._api_key,
                                 base_url=self._base_url)
        try:
            await handle._delete()
        except InstaboxError as exc:
            if exc.status == 404:
                return True
            raise
        return True

    async def ping(self) -> str:
        usage = await _json_request(
            self._api_key, self._base_url, "GET", "/v1/usage",
        )
        return f"{int(usage.get('machines') or 0)} machine(s) in the account"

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
            params: dict = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await _json_request(
                self._api_key, self._base_url, "GET", "/v1/machines", params=params,
            )
            for machine in page.get("machines") or []:
                if not isinstance(machine, dict):
                    continue
                # Only machines this control plane created: the account may
                # also hold the user's own machines or another control plane's
                # sandboxes, which must never be swept.
                if not str(machine.get("name") or "").startswith(OWNED_NAME_PREFIX):
                    continue
                if not is_owner(machine.get("metadata"), self._instance_id):
                    continue
                machine_id = str(machine.get("id") or "")
                if not machine_id or machine_id in referenced or machine_id in seen_orphans:
                    continue
                state = str(machine.get("state") or "").lower()
                if state in ("deleting", "deleted"):
                    continue
                created = _created_timestamp(machine)
                if created is None or created > cutoff:
                    continue
                seen_orphans.add(machine_id)
                orphans.append(machine_id)
            cursor = page.get("nextCursor")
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
                logger.warning("instabox: terminating orphan %s failed: %r", sandbox_id, exc)
        return killed
