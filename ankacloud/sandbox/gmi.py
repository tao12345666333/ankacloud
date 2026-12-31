"""GMI Sandbox implementation of the SandboxProvider protocol.

A GMI sandbox is launched from a **template** (``template_id``; there is no
"base image" launch) and driven over two planes: the control plane
(``https://console.gmicloud.ai/api/v2``, ``Authorization: Bearer <key>``) for
lifecycle, and a per-sandbox data plane (``https://{sandbox_key}.{domain}``,
``X-Access-Token``) for commands and files. The SDK (``gmi-sandbox-sdk``,
imported as ``sandbox_sdk``) wraps both, so this module only adapts shapes.

Verified against the live API (gmi-sandbox-sdk 1.3.0, idc us-central-iowa16):

- commands run as **root** with ``HOME=/workspace`` and cwd ``/workspace``, and
  the image also exports ``XDG_CONFIG_HOME=/workspace/.config``; the agent
  layout assumes ``/home/user``, so every command this handle runs gets
  ``HOME=/home/user`` and ``XDG_CONFIG_HOME=/home/user/.config`` (and
  ``create`` makes sure that directory exists). ``anka serve`` is exec'd with
  the same two values. Without the second one ankaloop reads a config.toml
  from ``/workspace/.config/ankaloop`` and silently runs its built-in default
  provider (``gmi`` at api.gmi-serving.com), which fails every turn with a
  provider 401 no matter what the control plane rendered.
- the data plane needs the tokens from create/connect, so every handle holds a
  *connected* sandbox; ``get()`` alone cannot run anything ("Sandbox has no
  data-plane access token").
- ``commands.run(wait=True)`` returns after ~25 s with the execution still
  ``running``; longer commands are started with ``wait=False`` and polled.
  ``execution_timeout_seconds`` (max 3600) is what the *sandbox* allows a
  command to run, and the data plane uses 300 s when it is omitted.
- a process started with its stdio detached survives the exec stream closing
  and survives pause/resume: after a pause/resume cycle the same PID was still
  writing to a file, and ``/proc/uptime`` showed no reboot.
- ``pause()`` preserves disk (except ``/tmp``) and processes; a paused sandbox
  is bounded by ``paused_expire_at`` and does not consume runtime. The
  reconciler therefore parks idle sandboxes, like E2B.
- the machine size is fixed by the template's product; a launch-time
  ``product`` override is rejected in this IDC ("the specification is fixed by
  the source artifact"), so the provider declares no ``sizing`` capability.
- the port URL is derived from the sandbox id: ``https://{port}-{sandbox_key}``
  ``.{domain}`` (documented). No token is needed unless the sandbox was
  created with ``secure=true``, which this adapter never sets.
"""

import asyncio
import logging
import shlex
import time
from datetime import datetime

from sandbox_sdk import AsyncSandboxClient, AuthenticationError, NotFoundError

from ..instance import is_owner, owner_metadata
from .base import CommandResult, SandboxHandle, Unsupported
from .catalog import GMI as SPEC

logger = logging.getLogger(__name__)

AGENT_HOME = "/home/user"
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
# Under the agent home, not /tmp: a pause drops /tmp but keeps the disk, and
# the log is what explains a bootstrap that did not come up.
RUNTIME_LOG = "/home/user/.ankacloud-bootstrap.log"

#: The data plane never tracks one command longer than this.
MAX_EXEC_SECONDS = 3600
#: The longest lifetime a data center accepts (``POST /sandboxes/{id}/timeout``).
MAX_LIFETIME_SECONDS = 86400

#: States in which a sandbox accepts data-plane calls.
RUNNING_STATES = frozenset({"running", "ready", "active"})
#: Execution states that never change again (``timed_out`` included).
TERMINAL_EXEC_STATES = frozenset({"succeeded", "failed", "error", "canceled",
                                  "cancelled", "timed_out"})
#: States that will not become usable.
FAILED_STATES = frozenset({"failed", "error", "cancelled", "canceled",
                           "deleted", "deleting", "stopped", "stopping"})

# Reuses the runtime the template already ships (the ankaloop image has
# ``anka`` on PATH) and installs ankaloop only when the image has none, which
# keeps a toolchain-only template working without a second GMI build.
RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
# The image sets XDG_CONFIG_HOME=/workspace/.config in every process it starts,
# and ankaloop reads config.toml from there. The control plane writes the
# thread's config to {AGENT_HOME}/.config/ankaloop, so the two must agree.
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
  "$UV" venv "$VENV" --python 3.12
  "$UV" pip install --python "$VENV/bin/python" ankaloop
  ANKA="$VENV/bin/anka"
fi
exec "$ANKA" serve --host 0.0.0.0 --port 8080 -w "$HOME" \\
  --api-key "${{ANKA_API_KEY:-}}"
"""


def _state(sandbox) -> str:
    """The plain state string of a sandbox (the SDK returns an enum or a str)."""
    value = getattr(sandbox, "state", None)
    return str(getattr(value, "value", value) or "").lower()


def _created_at(sandbox) -> float | None:
    """Epoch seconds of the sandbox's ``created_at``, or None when unparseable."""
    raw = (sandbox.data or {}).get("created_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


class GmiSandbox(SandboxHandle):
    """A connected GMI sandbox.

    The SDK keeps the data-plane transport on the client that created the
    sandbox, so the handle owns that client for as long as it is used (the
    create path writes the config, pushes the profile, installs the gitconfig
    and clones the repo through the same handle). ``kill`` closes it.
    """

    capabilities = SPEC.capabilities

    def __init__(self, sandbox, *, client: AsyncSandboxClient,
                 template: str | None = None) -> None:
        self._sandbox = sandbox
        self._client = client
        self._template = template

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._sandbox.sandbox_id

    @property
    def template(self) -> str | None:
        return self._template

    def url_for(self, port: int) -> str | None:
        """The port's public URL, derived from the sandbox id (documented).

        ``None`` only while the sandbox has no data-plane identity yet (before
        create/connect), which the control plane treats as "ask for a URL".
        """
        key = self._sandbox.data.get("sandbox_key")
        domain = self._sandbox.data.get("domain")
        if not key or not domain:
            return None
        return f"https://{port}-{key}.{domain}"

    @property
    def agent_url(self) -> str | None:
        return self.url_for(8080)

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        pass  # derived from the sandbox id; nothing to remember

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Every port is public already; the URL is a pattern, not an exposure."""
        url = self.url_for(port)
        if url is None:
            raise Unsupported("the sandbox has no data-plane identity to build a URL from")
        return url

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
            except Exception as exc:  # transport, not-yet-running data plane
                last_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f" — the bootstrap log is {RUNTIME_LOG}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        """Run a command; long ones are polled instead of using ``wait=True``.

        ``wait=True`` stops waiting after ~25 seconds and hands back a still
        running execution, so a clone or ``.agents/setup`` would look like it
        failed. The poll interval grows to several seconds instead of the
        SDK's 2 s cap, because a 15-minute setup step would otherwise spend
        hundreds of requests on status checks.

        ``HOME`` and ``XDG_CONFIG_HOME`` default to the agent home: the data
        plane's own default is ``/workspace`` (and the image exports
        ``XDG_CONFIG_HOME=/workspace/.config``), while the agent's layout —
        ``~/.config/ankaloop/config.toml``, the repo checkout, ``git config``
        — assumes ``/home/user``.
        """
        # The agent home wins over a project env var: the layout and the config
        # the control plane writes both live there.
        env = {**(envs or {}), "HOME": AGENT_HOME, "XDG_CONFIG_HOME": f"{AGENT_HOME}/.config"}
        limit = max(1, min(int(timeout), MAX_EXEC_SECONDS))
        try:
            try:
                execution = await self._start(cmd, env, cwd, limit)
            except AuthenticationError:
                # Extending a sandbox's lifetime re-signs its data-plane token
                # in some data centers ("call connect again"), so a handle the
                # reconciler extended underneath a turn holds a stale one.
                await self._reconnect()
                execution = await self._start(cmd, env, cwd, limit)
            deadline = time.monotonic() + limit + 30
            delay = 0.5
            while str(execution.status or "").split(".")[-1].lower() not in TERMINAL_EXEC_STATES:
                if time.monotonic() >= deadline:
                    await self._cancel(execution)
                    return CommandResult(124, execution.stdout or "",
                                         f"timed out after {limit}s")
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 5.0)
                try:
                    await execution.refresh()
                except Exception:  # a lost status poll is not a lost command
                    logger.debug("gmi: refreshing execution %s failed", execution.execution_id,
                                 exc_info=True)
        except Exception as exc:
            raise RuntimeError(f"gmi exec failed: {type(exc).__name__}: {exc}") from exc
        status = str(execution.status or "").split(".")[-1].lower()
        if status == "timed_out":
            return CommandResult(124, execution.stdout or "",
                                 (execution.stderr or "") + f"timed out after {limit}s")
        code = execution.exit_code
        if code is None:
            # A terminal state without an exit code is a failure the data plane
            # could not express (killed, OOM); 1 keeps result.ok false.
            code = 1
        return CommandResult(code, execution.stdout or "", execution.stderr or "")

    async def _start(self, cmd: str, env: dict[str, str], cwd: str | None, limit: int):
        return await self._sandbox.commands.run(
            cmd, cwd=cwd or AGENT_HOME, envs=env, wait=False,
            execution_timeout_seconds=limit,
        )

    async def _reconnect(self) -> None:
        """Fetch fresh data-plane tokens (a lifetime extension may re-sign them)."""
        self._sandbox = await self._client.sandboxes.connect(self.sandbox_id)

    @staticmethod
    async def _cancel(execution) -> None:
        try:
            await execution.cancel()
        except Exception:  # it may have finished between the wait and the cancel
            logger.debug("gmi: cancelling %s failed", execution.execution_id, exc_info=True)

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode() if isinstance(data, str) else data
        try:
            await self._sandbox.files.write(path, payload)
        except Exception:
            # The files API creates missing parents, but a path under a
            # directory it cannot create (a fresh sandbox's home) still needs
            # the shell; retry once after making it.
            parent = path.rsplit("/", 1)[0]
            if parent and parent != path:
                await self.run(f"mkdir -p {shlex.quote(parent)}", timeout=30)
            await self._sandbox.files.write(path, payload)

    async def files_read(self, path: str) -> str:
        try:
            content = await self._sandbox.files.read(path)
        except NotFoundError as exc:
            raise FileNotFoundError(path) from exc
        return content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        # The exec stream closes when the command's stdio does, so the daemon
        # detaches its own streams; a pause keeps it running (verified).
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"setsid nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60, envs=envs,
        )

    async def pause(self) -> None:
        await self._sandbox.pause()

    async def kill(self) -> None:
        await self._sandbox.delete()
        await self._client.aclose()


class GmiSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _client(self) -> AsyncSandboxClient:
        return AsyncSandboxClient(
            api_key=self.settings["api_key"],
            base_url=(self.settings.get("base_url") or "").strip() or None,
        )

    def default_template(self) -> str | None:
        return (self.settings.get("template") or "").strip() or None

    def _idc(self) -> str | None:
        return (self.settings.get("idc_name") or "").strip() or None

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None) -> GmiSandbox:
        template = template if template is not None else self.default_template()
        if not template:
            # GMI has no base-image launch: the size, the image and the
            # toolchain all come from the template.
            raise ValueError(
                "GMI starts a sandbox from a template: set Template on the sandbox "
                "provider (the template id from the GMI console)"
            )
        client = self._client()
        created_id = None
        try:
            sandbox = await client.sandboxes.create(
                template_id=template,
                idc_name=self._idc(),
                # The control plane bounds a sandbox itself (the reconciler
                # extends it while a turn runs).
                timeout=max(60, min(int(timeout), MAX_LIFETIME_SECONDS)),
                env_vars=envs,
                metadata=owner_metadata(self._instance_id),
            )
            created_id = sandbox.sandbox_id
            await sandbox.wait_until_running(timeout=300)
            # Commands and files need the data-plane tokens, which only
            # create/connect return.
            sandbox = await client.sandboxes.connect(created_id)
        except Exception:
            await _discard(client, created_id)
            await client.aclose()
            raise
        handle = GmiSandbox(sandbox, client=client, template=template)
        try:
            # The data plane's default home is /workspace; create the one the
            # agent layout uses before anything writes into it.
            await handle.run(f"mkdir -p {AGENT_HOME}", timeout=30, cwd="/")
            if config_toml is not None:
                # The runtime script starts `anka serve` immediately; write the
                # config first so it never runs on ankaloop's built-in provider.
                await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml", config_toml)
            await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                      log_path=RUNTIME_LOG, envs=envs)
        except Exception:
            # The sandbox exists; the caller has no id for it to kill, so the
            # orphan sweep is the only thing that would ever reclaim it.
            await _discard(client, created_id)
            await client.aclose()
            raise
        return handle

    async def connect(self, sandbox_id: str, *, timeout: float) -> GmiSandbox:
        """Connect to a sandbox, resuming it first when it is paused.

        A paused sandbox rejects ``connect`` with 409 and a pause that is still
        in flight rejects ``resume`` with 409, so the state is polled until it
        is running before the data-plane tokens are fetched.
        """
        client = self._client()
        try:
            sandbox = await _ensure_running(client, sandbox_id, timeout)
        except Exception:
            await client.aclose()
            raise
        try:
            sandbox = await client.sandboxes.connect(sandbox_id)
        except Exception:
            await client.aclose()
            raise
        return GmiSandbox(sandbox, client=client)

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Reset the time-to-live (extend-only semantics live in the API).

        Only a running or paused sandbox accepts it; a paused one keeps its
        budget for the next awake period, which is exactly what the reconciler
        wants while a turn runs.
        """
        client = self._client()
        try:
            sandbox = await client.sandboxes.get(sandbox_id)
            await sandbox.set_timeout(max(60, min(int(timeout), MAX_LIFETIME_SECONDS)))
        finally:
            await client.aclose()

    async def kill_id(self, sandbox_id: str) -> bool:
        client = self._client()
        try:
            sandbox = await client.sandboxes.get(sandbox_id)
            try:
                await sandbox.delete()
            except NotFoundError:
                pass  # already gone, which is what we wanted
            return True
        except NotFoundError:
            return True
        finally:
            await client.aclose()

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        """Live sandbox ids this instance owns that no thread points at.

        Only sandboxes whose metadata carries this control plane's instance id
        are candidates; another control plane sharing the account (or a legacy
        untagged sandbox) is never swept. GMI lists exactly the actionable
        states (provisioning, running, pausing, paused, resuming, updating,
        checkpointing, failed), so a terminated sandbox never shows up.
        ``created_at`` guards a create that has not recorded its id on the
        thread yet.
        """
        if not self._instance_id:
            return []
        client = self._client()
        cutoff = time.time() - min_age
        try:
            orphans: list[str] = []
            page = 1
            while True:
                listing = await client.sandboxes.list(page=page, page_size=100)
                for sandbox in listing.items:
                    if sandbox.sandbox_id in referenced:
                        continue
                    if not is_owner((sandbox.data or {}).get("metadata"), self._instance_id):
                        continue
                    created = _created_at(sandbox)
                    if created is None or created > cutoff:
                        continue
                    orphans.append(sandbox.sandbox_id)
                if not listing.items or page * listing.page_size >= listing.total:
                    return orphans
                page += 1
        finally:
            await client.aclose()

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        killed = 0
        for sandbox_id in sandbox_ids:
            try:
                await self.kill_id(sandbox_id)
                killed += 1
            except Exception as exc:
                logger.warning("gmi: terminating orphan %s failed: %r", sandbox_id, exc)
        return killed

    async def ping(self) -> str:
        client = self._client()
        try:
            listing = await client.sandboxes.list(page=1, page_size=1)
            return f"{listing.total} sandbox(es) in the account"
        finally:
            await client.aclose()

    async def templates(self) -> list[dict]:
        """The account's templates, ready for the Web UI's template picker.

        Each entry carries the machine size the template was built with — the
        only size a GMI sandbox can have (a launch-time product override is
        rejected in the data centers this adapter was verified against).
        """
        client = self._client()
        try:
            listing = await client.templates.list(page=1, page_size=100,
                                                  idc_name=self._idc())
            out = []
            for template in listing.items:
                data = template.data
                resources = data.get("resources") or {}
                out.append({
                    "id": data.get("id"),
                    "name": data.get("name") or data.get("id"),
                    "names": [],
                    "cpu": resources.get("cpu_count"),
                    "memory_mb": resources.get("memory_mb"),
                    "build_status": data.get("latest_build_status") or data.get("status") or "",
                })
            out.sort(key=lambda t: (t["build_status"] != "ready", t["name"] or ""))
            return out
        finally:
            await client.aclose()

    async def template_size(self, name: str) -> dict | None:
        """``{"cpu", "memory_mb"}`` of a template, or None when it is unknown."""
        wanted = (name or "").strip()
        if not wanted:
            return None
        for template in await self.templates():
            if wanted in (template["id"], template["name"], *template["names"]):
                return {"cpu": template["cpu"], "memory_mb": template["memory_mb"]}
        return None


async def _discard(client: AsyncSandboxClient, sandbox_id: str | None) -> None:
    """Delete a sandbox create() started but could not hand to the caller."""
    if not sandbox_id:
        return
    try:
        sandbox = await client.sandboxes.get(sandbox_id)
        await sandbox.delete()
    except Exception:
        logger.warning("gmi: could not delete sandbox %s after a failed create",
                       sandbox_id, exc_info=True)


async def _ensure_running(client: AsyncSandboxClient, sandbox_id: str,
                          timeout: float):
    """The sandbox's detail, with a paused one resumed and waited for."""
    deadline = time.monotonic() + timeout
    while True:
        sandbox = await client.sandboxes.get(sandbox_id)
        state = _state(sandbox)
        if state in RUNNING_STATES:
            return sandbox
        if state in FAILED_STATES:
            raise RuntimeError(f"sandbox {sandbox_id} is {state}")
        if state == "paused":
            # 409 while a pause is still in flight; the next tick retries.
            try:
                await sandbox.resume()
            except Exception as exc:
                logger.debug("gmi: resume of %s not accepted yet: %r", sandbox_id, exc)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"sandbox {sandbox_id} did not reach running within {timeout}s "
                f"(last state {state or 'unknown'})"
            )
        await asyncio.sleep(1.0)
