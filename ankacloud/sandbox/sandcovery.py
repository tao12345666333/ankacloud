"""Sandcovery implementation of the SandboxProvider protocol.

Sandcovery (sandcovery.com) is one API in front of many sandbox providers:
a create names a slug such as ``sandcovery/2x4`` and Sandcovery ranks the
candidates (price, latency or uptime) and falls back to the next provider when
a create fails. Every sandbox is then driven through the same REST API
(``https://www.sandcovery.com/api/v1``, ``Authorization: Bearer <key>``):
lifecycle, commands, files, ports and TTL extensions.

Verified against the live API (2026-12-30, enterprise credit, default
``sandcovery/2x4`` routed to runcloud):

- ``create`` answers the running sandbox directly (``201``); when a response
  says ``creating`` the adapter polls ``GET /sandboxes/{id}`` until it runs.
  A sandbox's size and provider come from the slug, not from create flags, so
  this provider takes no per-thread vCPU/RAM override.
- commands run as the provider's user (runcloud: root, ``HOME=/root``); the
  agent layout assumes ``/home/user``, so ``create`` makes that directory and
  every command and ``anka serve`` pin ``HOME`` and ``XDG_CONFIG_HOME`` there.
  Some routed images (runcloud's) ship without ``git``; the bootstrap script
  installs it with apt when it is missing.
- a sandbox ends at its TTL (60–86400 s, counted from creation, paused time
  normally stops the clock). ``POST /extend`` can only raise the TTL, so
  ``set_timeout`` computes the new TTL from the current expiry instead of
  sending the timeout as a fresh lifetime.
- port previews come from ``GET /sandboxes/{id}/ports/{port}``. The signed URL
  expires, but its ``machine_token`` works until the sandbox is deleted, and
  the host itself is derived from the sandbox id, so the adapter returns
  ``https://<id>-<port>.sandcovery.app`` and sends the token in the
  ``X-Sandcovery-Preview-Token`` header (``traffic_headers``).
- ``POST /pause`` / ``POST /resume`` keep memory and processes on providers
  that support pause (runcloud did: a background server answered after
  resume). A routed provider without pause answers ``422 unsupported``.
- orphan cleanup only considers sandboxes named ``ankacloud-<instance>-*``
  where the instance segment is derived from this control plane's instance id:
  the account may also hold the user's own sandboxes, another control plane's
  sandboxes, or legacy untagged ``ankacloud-*`` sandboxes, which must never be
  swept.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shlex
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse

import httpx

from ..instance import name_tag
from .base import CommandResult, SandboxHandle, Unsupported
from .catalog import SANDCOVERY as SPEC

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://www.sandcovery.com"
API_PREFIX = "/api/v1"
AGENT_HOME = "/home/user"
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"

MAX_EXEC_SECONDS = 86400
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 86400
#: Prefix of names this control plane gives its sandboxes; the orphan sweep
#: ignores anything else in the account.
OWNED_NAME_PREFIX = "ankacloud-"
DEFAULT_SLUG = "sandcovery/2x4"
TOKEN_HEADER = "X-Sandcovery-Preview-Token"

#: Preview machine tokens, keyed by (sandbox id, port). The portal builds a
#: fresh handle for each request but reuses its cached upstream URL, so the
#: token has to outlive the handle that exposed the port.
_PORT_TOKENS: dict[tuple[str, int], str] = {}

RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
export XDG_CONFIG_HOME="$HOME/.config"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
mkdir -p "$HOME/.config/ankaloop"
missing=""
command -v git >/dev/null 2>&1 || missing="$missing git"
command -v curl >/dev/null 2>&1 || missing="$missing curl"
if [ -n "$missing" ] && command -v apt-get >/dev/null 2>&1; then
  if [ "$(id -u)" -eq 0 ]; then
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $missing || true
  elif command -v sudo >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $missing || true
  fi
fi
VENV={VENV_DIR}
if [ -x "$VENV/bin/anka" ]; then
  ANKA="$VENV/bin/anka"
elif command -v anka >/dev/null 2>&1; then
  ANKA="$(command -v anka)"
else
  if ! command -v uv >/dev/null 2>&1; then
    if command -v curl >/dev/null 2>&1; then
      curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v python3 >/dev/null 2>&1; then
      python3 -c 'import urllib.request; print(urllib.request.urlopen("https://astral.sh/uv/install.sh").read().decode())' | sh
    fi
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


class SandcoveryError(RuntimeError):
    """An error body from the Sandcovery API."""

    def __init__(self, status: int, code: str, message: str, *,
                 reason: str | None = None,
                 sandbox_status: str | None = None) -> None:
        super().__init__(f"sandcovery API {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason
        self.sandbox_status = sandbox_status


async def _http(api_key: str, base_url: str, method: str, path: str, *,
                params: dict | None = None, json: dict | None = None,
                content: bytes | str | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 60.0) -> httpx.Response:
    """One HTTP call to the Sandcovery API (kept separate so tests can stub it)."""
    merged = {"Authorization": f"Bearer {api_key}"}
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
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get("error") or "http_error")
    message = str(payload.get("message") or response.text or f"HTTP {response.status_code}")
    raise SandcoveryError(
        response.status_code, code, message,
        reason=payload.get("reason"),
        sandbox_status=payload.get("sandbox_status"),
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


def _lower_exec_timeout(exc: SandcoveryError, limit: int) -> int:
    """The retry timeout for a 422 exec rejection, or ``limit`` to stop."""
    if exc.status != 422 or exc.code != "unsupported":
        return limit
    match = re.search(r"timeout_seconds\D*(\d+)", exc.message)
    if match:
        value = int(match.group(1))
        if 0 < value < limit:
            return value
    for candidate in (600, 300, 60):
        if candidate < limit:
            return candidate
    return limit


def _timestamp(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _preview_base(url: object) -> str | None:
    """The bare origin of a preview URL (its signed query is not reusable)."""
    if not isinstance(url, str) or not url:
        return None
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


class SandcoverySandbox(SandboxHandle):
    capabilities = SPEC.capabilities
    #: create() installs and starts ankaloop itself (there is no template that
    #: already runs ``anka serve``), so the runner skips its extra config write.
    used_bootstrap = True

    def __init__(self, sandbox_id: str, *, api_key: str, base_url: str,
                 template: str | None = None, agent_token: str | None = None) -> None:
        self._sandbox_id = sandbox_id
        self._api_key = api_key
        self._base_url = base_url
        self._template = template
        self._agent_url: str | None = None
        self._agent_token = agent_token
        self._urls: dict[int, str] = {}
        self._port_tokens: dict[int, str] = {}
        if agent_token:
            self._port_tokens[8080] = agent_token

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
        """The port's host on sandcovery.app, derived from the sandbox id."""
        suffix = self._sandbox_id[len("sbx_"):] if self._sandbox_id.startswith("sbx_") else self._sandbox_id
        if not suffix:
            return None
        return f"https://{suffix}-{port}.sandcovery.app"

    def _token(self, port: int) -> str:
        if port == 8080 and self._agent_token:
            return self._agent_token
        return self._port_tokens.get(port) or _PORT_TOKENS.get((self._sandbox_id, port), "")

    @property
    def traffic_headers(self) -> dict[str, str]:
        token = self._token(8080)
        return {TOKEN_HEADER: token} if token else {}

    def traffic_headers_for(self, port: int) -> dict[str, str]:
        token = self._token(port)
        return {TOKEN_HEADER: token} if token else {}

    def api_key_headers(self, api_key: str) -> dict[str, str]:
        """Some routed providers' preview proxy (InstaBox) drops Authorization.

        ``anka serve`` also authenticates with ``X-API-Key``, so send the key
        there as well and the proxy cannot lose it.
        """
        return {"X-API-Key": api_key} if api_key else {}

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Return the port's public URL and remember its preview token."""
        preview = await _json_request(
            self._api_key, self._base_url, "GET",
            f"{API_PREFIX}/sandboxes/{self._sandbox_id}/ports/{port}",
            params={"ttl_seconds": max(MIN_TTL_SECONDS, int(ttl))},
        )
        token = str(preview.get("machine_token") or "")
        url = _preview_base(preview.get("url")) or self.url_for(port)
        if not url:
            raise RuntimeError(f"sandcovery did not return a URL for port {port}")
        self._urls[port] = url
        if port == 8080:
            self._agent_url = url
            self._agent_token = token or self._agent_token
        if token:
            self._port_tokens[port] = token
            _PORT_TOKENS[(self._sandbox_id, port)] = token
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
            except Exception as exc:  # transport, or a box that is still booting
                last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        env = {**(envs or {}), "HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        limit = max(1, min(int(timeout), MAX_EXEC_SECONDS))
        while True:
            body: dict = {"command": cmd, "timeout_seconds": limit, "env": env,
                          "cwd": cwd or AGENT_HOME}
            try:
                result = await _json_request(
                    self._api_key, self._base_url, "POST",
                    f"{API_PREFIX}/sandboxes/{self._sandbox_id}/exec",
                    body=body, timeout=float(limit) + 120.0,
                )
                break
            except SandcoveryError as exc:
                # A routed provider can cap a foreground command below the
                # request (InstaBox: 600 s). The API rejects it before running
                # anything, so retry with the limit it names.
                lowered = _lower_exec_timeout(exc, limit)
                if lowered < limit:
                    logger.info("sandcovery: retrying exec with timeout %ss (%s)",
                                lowered, exc.message)
                    limit = lowered
                    continue
                raise
        exit_code = int(result.get("exit_code", 1))
        if result.get("timed_out"):
            exit_code = 124
        return CommandResult(exit_code, str(result.get("stdout") or ""),
                             str(result.get("stderr") or ""))

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        response = await _http(
            self._api_key, self._base_url, "PUT",
            f"{API_PREFIX}/sandboxes/{self._sandbox_id}/files/content",
            params={"path": path}, content=payload,
            headers={"Content-Type": "application/octet-stream"}, timeout=120.0,
        )
        _raise_for_status(response)

    async def files_read(self, path: str) -> str:
        response = await _http(
            self._api_key, self._base_url, "GET",
            f"{API_PREFIX}/sandboxes/{self._sandbox_id}/files/content",
            params={"path": path}, timeout=120.0,
        )
        if response.status_code == 404:
            raise FileNotFoundError(path)
        _raise_for_status(response)
        return response.content.decode("utf-8", "replace")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        # The exec call returns when the command ends, so detach the daemon's
        # streams; the routed provider keeps it running (verified on runcloud).
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60, cwd=AGENT_HOME, envs=envs,
        )

    async def pause(self) -> None:
        try:
            await _json_request(
                self._api_key, self._base_url, "POST",
                f"{API_PREFIX}/sandboxes/{self._sandbox_id}/pause", timeout=60.0,
            )
        except SandcoveryError as exc:
            if exc.status == 422 and exc.code == "unsupported":
                raise Unsupported(f"the routed provider cannot pause: {exc.message}") from exc
            raise

    async def kill(self) -> None:
        try:
            await _json_request(
                self._api_key, self._base_url, "DELETE",
                f"{API_PREFIX}/sandboxes/{self._sandbox_id}", timeout=60.0,
            )
        except SandcoveryError as exc:
            if exc.status == 404:
                return
            if exc.status == 409 and exc.sandbox_status in ("destroying", "destroyed", "failed"):
                return
            raise


class SandcoverySandboxProvider:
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

    @property
    def _slug(self) -> str:
        return ((self.settings.get("slug") or "").strip() or DEFAULT_SLUG)

    def default_template(self) -> str | None:
        return (self.settings.get("image") or "").strip() or None

    def _owned_name(self) -> str:
        suffix = uuid.uuid4().hex[:8]
        tag = name_tag(self._instance_id)
        if tag:
            return f"{OWNED_NAME_PREFIX}{tag}-{suffix}"
        return f"{OWNED_NAME_PREFIX}{suffix}"

    def _handle(self, data: dict | str, *, template: str | None = None,
                agent_token: str | None = None) -> SandcoverySandbox:
        if isinstance(data, str):
            sandbox_id = data
        else:
            sandbox_id = str(data.get("id") or "")
            if not sandbox_id:
                raise RuntimeError(f"sandcovery returned no sandbox id: {data!r}")
            if template is None:
                template = data.get("image") or None
        return SandcoverySandbox(
            sandbox_id, api_key=self._api_key, base_url=self._base_url,
            template=template, agent_token=agent_token,
        )

    async def _get(self, sandbox_id: str) -> dict:
        return await _json_request(
            self._api_key, self._base_url, "GET",
            f"{API_PREFIX}/sandboxes/{sandbox_id}",
        )

    async def _wait_running(self, sandbox_id: str, *, timeout: float) -> dict:
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            data = await self._get(sandbox_id)
            status = str(data.get("status") or "").lower()
            if status == "running":
                return data
            if status == "paused":
                await self._resume(sandbox_id)
            elif status in ("destroying", "destroyed", "failed"):
                raise RuntimeError(f"sandcovery sandbox {sandbox_id} is {status}")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"sandcovery sandbox {sandbox_id} not running within {timeout}s "
                    f"(last status {status or 'unknown'})"
                )
            await asyncio.sleep(1.0)

    async def _resume(self, sandbox_id: str) -> dict:
        """Resume a paused sandbox; an already running one is left alone."""
        try:
            return await _json_request(
                self._api_key, self._base_url, "POST",
                f"{API_PREFIX}/sandboxes/{sandbox_id}/resume", timeout=60.0,
            )
        except SandcoveryError as exc:
            if exc.status == 409:
                # "Any other answers 409": re-read and let the caller decide.
                return await self._get(sandbox_id)
            raise

    async def _load_agent_port(self, handle: SandcoverySandbox) -> None:
        """Fetch the agent port's preview token so connect() can reach it."""
        try:
            await handle.expose(8080, ttl=3600)
        except Exception as exc:
            logger.warning("sandcovery: could not load the agent port of %s: %r",
                           handle.sandbox_id, exc)

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> SandcoverySandbox:
        image = template if template is not None else self.default_template()
        ttl = max(MIN_TTL_SECONDS, min(int(timeout), MAX_TTL_SECONDS))
        body: dict = {
            "slug": self._slug,
            "ttl_seconds": ttl,
            "name": self._owned_name(),
            "ports": [8080],
        }
        if envs:
            body["env"] = envs
        if image:
            body["image"] = image
        data = await _json_request(
            self._api_key, self._base_url, "POST", f"{API_PREFIX}/sandboxes",
            body=body, headers=_idempotency_headers(), timeout=300.0,
        )
        sandbox_id = str(data.get("id") or "")
        if not sandbox_id:
            raise RuntimeError(f"sandcovery create returned no sandbox id: {data!r}")
        try:
            status = str(data.get("status") or "").lower()
            if status != "running":
                data = await self._wait_running(sandbox_id, timeout=300.0)
            handle = self._handle(data, template=image)
            # The agent layout assumes /home/user; routed providers may run as
            # root or as an unprivileged user with sudo. Create it writable by
            # the login user either way (InstaBox runs as uid 1000, and its
            # files API writes as that user).
            prepared = await handle.run(
                f"mkdir -p {shlex.quote(AGENT_HOME)} 2>/dev/null && "
                f"[ -w {shlex.quote(AGENT_HOME)} ] || "
                f"(sudo mkdir -p {shlex.quote(AGENT_HOME)} && "
                f"sudo chown \"$(id -u):$(id -g)\" {shlex.quote(AGENT_HOME)})",
                timeout=60, cwd="/",
            )
            if not prepared.ok:
                raise RuntimeError(
                    f"sandcovery: could not create {AGENT_HOME}: "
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
                logger.warning("sandcovery: cleanup of %s failed: %r", sandbox_id, exc)
            raise

    async def connect(self, sandbox_id: str, *, timeout: float) -> SandcoverySandbox:
        data = await self._wait_running(sandbox_id, timeout=timeout)
        # Load the agent port token before returning: the runner reuses the
        # recorded URL after a pause/resume and sends traffic_headers with it.
        handle = self._handle(data)
        await self._load_agent_port(handle)
        return handle

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        target = max(MIN_TTL_SECONDS, min(int(timeout), MAX_TTL_SECONDS))
        data = await self._get(sandbox_id)
        current_ttl = int(data.get("ttl_seconds") or 0)
        expires = _timestamp(data.get("expires_at"))
        if expires is not None:
            remaining = expires - time.time()
            if remaining >= target:
                return
            new_ttl = current_ttl + math.ceil(target - remaining)
        else:
            new_ttl = current_ttl + target
        if current_ttl >= MAX_TTL_SECONDS:
            return
        new_ttl = max(current_ttl + 1, min(new_ttl, MAX_TTL_SECONDS))
        try:
            await _json_request(
                self._api_key, self._base_url, "POST",
                f"{API_PREFIX}/sandboxes/{sandbox_id}/extend",
                body={"ttl_seconds": new_ttl}, timeout=60.0,
            )
        except SandcoveryError as exc:
            # A routed provider can cap the TTL below 24 h; the sandbox is
            # still alive, and failing the reconciler's extend would mark a
            # running turn idle, so only the extension is skipped.
            if exc.status == 422 and exc.code == "unsupported":
                logger.warning("sandcovery: extend of %s unsupported: %s", sandbox_id, exc.message)
                return
            raise

    async def kill_id(self, sandbox_id: str) -> bool:
        try:
            await _json_request(
                self._api_key, self._base_url, "DELETE",
                f"{API_PREFIX}/sandboxes/{sandbox_id}", timeout=60.0,
            )
        except SandcoveryError as exc:
            if exc.status == 404:
                return True
            if exc.status == 409 and exc.sandbox_status in ("destroying", "destroyed", "failed"):
                return True
            raise
        return True

    async def ping(self) -> str:
        page = await _json_request(
            self._api_key, self._base_url, "GET", f"{API_PREFIX}/sandboxes",
            params={"limit": 100},
        )
        items = [s for s in (page.get("data") or []) if isinstance(s, dict)]
        suffix = "+" if page.get("next_cursor") else ""
        return f"{len(items)}{suffix} sandbox(es) in the account"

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
            page = await _json_request(
                self._api_key, self._base_url, "GET", f"{API_PREFIX}/sandboxes",
                params=params,
            )
            for sandbox in page.get("data") or []:
                if not isinstance(sandbox, dict):
                    continue
                # Only sandboxes this control plane created: the organization
                # may also hold the user's own sandboxes, another control
                # plane's sandboxes, or legacy untagged ones, which must never
                # be swept.
                if not str(sandbox.get("name") or "").startswith(owned_prefix):
                    continue
                sandbox_id = str(sandbox.get("id") or "")
                if not sandbox_id or sandbox_id in referenced or sandbox_id in seen_orphans:
                    continue
                status = str(sandbox.get("status") or "").lower()
                if status in ("destroying", "destroyed", "failed"):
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
                logger.warning("sandcovery: terminating orphan %s failed: %r", sandbox_id, exc)
        return killed
