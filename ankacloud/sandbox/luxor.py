"""Luxor Sandbox implementation of the SandboxProvider protocol.

Luxor is Tenki Sandbox under its new name: the SDK is published as
``luxor-ai`` and imported as ``luxor_ai``, and the API default endpoint is
``https://api.luxor.ai``. Everything below is unchanged from the shipped
implementation only where the runtime did not change — the guest image still
creates an unprivileged ``tenki`` user whose home is ``/home/tenki``, and the
files API is still rooted there. Those names are the SDK's, not branding this
project keeps.

A Luxor session is a full Ubuntu VM: commands run as the unprivileged
``tenki`` user (passwordless sudo), the home is ``/home/tenki``, and its
files API is rooted there. The control plane's agent layout assumes
``/home/user`` (``~/.config/ankaloop``, the repo checkout), so the runtime is
started as root: it creates ``/home/user`` owned by ``tenki`` and then runs
``anka serve`` as that user (see ``RUNTIME_SCRIPT``).

Verified against the live API: a process started over exec with its stdio
detached survives the exec stream closing, a pause keeps the disk and
resumes in a few seconds, and an exposed port serves plain HTTPS (no token).
A pause keeps the VM's memory checkpoint, which is not free, so Luxor is
declared without the ``pause`` capability and idle sandboxes are killed
instead (the session is restored from the control plane's backup).

Every session carries a platform-side ``max_duration`` and is never sticky:
a sticky session outlives its control-plane row forever and bills until
someone terminates it by hand, which is not observable from inside a
sandbox. The reconciler's orphan sweep (``list_unreferenced``) covers the
rest.
"""

import asyncio
import logging
import shlex
import time

from luxor_ai import AsyncClient
from luxor_ai import SessionNotFoundError
# The public ``luxor_ai`` namespace only re-exports the documented names; the
# implementation package is still ``tenki_sandbox`` and has no Luxor alias, so
# the two modules this adapter reaches into (the generated protobuf bindings
# and the background-process handle) are imported from there.
from tenki_sandbox._pb import pb
from tenki_sandbox.aio.process import AsyncProcess

from ..instance import is_owner, owner_metadata
from .base import CommandResult, SandboxHandle, Unsupported
from .catalog import LUXOR as SPEC

logger = logging.getLogger(__name__)

AGENT_HOME = "/home/user"
VENV_DIR = "/opt/ankacloud/venv"
RUNTIME_LOG = "/tmp/ankacloud-bootstrap.log"

#: The VM's unprivileged user and the files API root. The runtime still ships
#: these names unchanged, so they must not follow the product rename.
GUEST_USER = "tenki"
GUEST_HOME = "/home/tenki"
RUNTIME_SCRIPT_PATH = f"{GUEST_HOME}/ankacloud-runtime.sh"

# A session is created with a platform-side deadline (never sticky) so Luxor
# reaps it even when the control plane is not running; the reconciler extends
# it on every turn. The floor keeps a short SANDBOX_TIMEOUT_SECONDS from
# killing a sandbox mid-turn.
MIN_LIFETIME_SECONDS = 900
LIFETIME_FACTOR = 6

#: States in which a session is still billing compute. The orphan sweep lists
#: exactly these, so a terminated (or shutting-down) session is never a
#: candidate however long it lingers in the workspace listing.
LIVE_STATES = [
    pb.SESSION_STATE_CREATING,
    pb.SESSION_STATE_RUNNING,
    pb.SESSION_STATE_PAUSED,
    pb.SESSION_STATE_PAUSING,
    pb.SESSION_STATE_RESUMING,
]

# Runs as root. uv and Python 3.12 ship with the base image; ankaloop is
# installed once into a root-owned venv, the agent's home is created and
# handed to the unprivileged user, then `anka serve` execs as that user.
RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
VENV={VENV_DIR}
if [ ! -x "$VENV/bin/anka" ]; then
  mkdir -p "$(dirname "$VENV")"
  uv venv "$VENV" --python 3.12
  uv pip install --python "$VENV/bin/python" ankaloop
fi
mkdir -p {AGENT_HOME}/.config/ankaloop
chown -R {GUEST_USER}:{GUEST_USER} {AGENT_HOME}
exec setpriv --reuid={GUEST_USER} --regid={GUEST_USER} --init-groups \\
  env HOME={AGENT_HOME} PATH={VENV_DIR}/bin:/usr/local/bin:/usr/bin:/bin \\
  "$VENV/bin/anka" serve --host 0.0.0.0 --port 8080 -w {AGENT_HOME} \\
  --api-key "${{ANKA_API_KEY:-}}"

"""


class LuxorSandbox(SandboxHandle):
    capabilities = SPEC.capabilities
    # The agent URL is a preview URL assigned when 8080 is exposed; the
    # runner fills it in (and records it on the thread) on first use.
    agent_url: str | None = None

    def __init__(self, session, *, client: AsyncClient, image: str | None = None) -> None:
        self._session = session
        self._client = client
        self._image = image
        self._proc: AsyncProcess | None = None
        self._urls: dict[int, str] = {}  # port -> preview URL

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._session.id

    @property
    def template(self) -> str | None:
        return self._image

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Expose ``port`` and return its public URL (capability ``ports``).

        Luxor assigns a preview URL per exposure (the host pattern is not a
        contract), so unlike E2B a port's URL has to be asked for.
        """
        exposed = await self._session.expose_port(port, ttl=ttl)
        return exposed.url

    async def wait_ready(self, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            result = await self.run("curl -fs -m 5 localhost:8080/api/v1/health", timeout=20)
            if result.ok:
                return
            last_error = f"exit={result.exit_code} stderr={result.stderr.strip()[:200]}"
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        result = await self._session.exec(
            "bash", "-c", cmd, cwd=cwd, env=envs, timeout=max(1, int(timeout)),
        )
        return CommandResult(result.exit_code, result.stdout_text, result.stderr_text)

    async def files_write(self, path: str, data: str | bytes) -> None:
        payload = data.encode() if isinstance(data, str) else data
        if self.supports("fs_home") or path.startswith(f"{GUEST_HOME}/"):
            await self._session.fs.write_bytes(path, payload)
            return
        # Outside the files API's root (the agent home is /home/user): write
        # through a shell as root, from a staging file inside the root.
        staging = f"{GUEST_HOME}/.ankacloud-upload-{abs(hash(path))}"
        await self._session.fs.write_bytes(staging, payload)
        result = await self.run(
            f"sudo mkdir -p {shlex.quote(path.rsplit('/', 1)[0])} && "
            f"sudo mv {shlex.quote(staging)} {shlex.quote(path)} && "
            f"sudo chown {GUEST_USER}:{GUEST_USER} {shlex.quote(path)}",
            timeout=60,
        )
        if not result.ok:
            raise RuntimeError(f"writing {path} failed: {result.stderr.strip()[:300]}")

    async def files_read(self, path: str) -> str:
        if self.supports("fs_home") or path.startswith(f"{GUEST_HOME}/"):
            return await self._session.fs.read_text(path)
        return await self._read_with_cat(path, sudo=True)

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        # The script runs as root, so it must live outside the files API root
        # or be written through the shell path above; write it as root.
        await self.files_write(path, script)
        # stdin stays open on purpose: closing it makes the guest agent kill
        # the process. The background process must not share the stream's
        # stdio, or this stream would never close.
        self._proc = await self._session.start(
            "sudo", "bash", "-c", f"bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            env=envs or None,
            timeout=0,
        )

    async def pause(self) -> None:
        raise Unsupported("Luxor sessions are not paused; idle ones are killed")

    async def kill(self) -> None:
        await self._session.close()


class LuxorSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _client(self) -> AsyncClient:
        return AsyncClient(
            auth_token=self.settings["api_key"],
            base_url=self.settings.get("base_url") or None,
        )

    #: How the platform allocates memory. Verified against the live API: a
    #: value that is not a multiple of this is rejected with the sandbox
    #: entering a terminal state, and 128 MiB (below the floor) cannot boot
    #: the base image at all. The catalogue declares the same constants so the
    #: save path rejects them up front (SizeBound on the LUXOR entry).
    MEMORY_STEP_MB = 128
    MEMORY_MIN_MB = 256

    def _size(self, vcpu: int | None, ram_mb: int | None) -> tuple[int, int]:
        cpu = int(self.settings.get("cpu_cores") or 2) if vcpu is None else int(vcpu)
        mem = int(self.settings.get("memory_mb") or 2048) if ram_mb is None else int(ram_mb)
        # Align up to the platform's allocation step; a project may carry an
        # unaligned value (2049, 2112, …) that the platform would reject.
        if mem < self.MEMORY_MIN_MB:
            mem = self.MEMORY_MIN_MB
        mem = -(-mem // self.MEMORY_STEP_MB) * self.MEMORY_STEP_MB
        return cpu, mem

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None) -> LuxorSandbox:
        client = self._client()
        cpu, mem = self._size(vcpu, ram_mb)
        image = template or self.settings.get("image") or None
        try:
            session = await client.create(
                name=f"ankacloud-{time.strftime('%H%M%S')}",
                cpu_cores=cpu,
                memory_mb=mem,
                env=envs,
                image=image,
                metadata=owner_metadata(self._instance_id),
                # Never sticky: Luxor reaps a session at max_duration on its
                # own, and a sticky one has no deadline at all — a lost
                # control-plane row then bills until someone notices (a
                # sandbox cannot be listed from inside another one). The
                # budget is generous because every turn extends it; this is
                # the backstop for a control plane that is not running.
                max_duration=max(timeout, MIN_LIFETIME_SECONDS) * LIFETIME_FACTOR,
            )
        except Exception:
            await client.close()
            raise
        handle = LuxorSandbox(session, client=client, image=image)
        # The files API is rooted at /home/tenki, so writing the agent's config
        # below goes through the shell as root, and the fallback's
        # `sudo mkdir -p` creates the agent home root-owned. Hand it to the
        # guest user right away: the runtime script also chowns it, but only
        # after installing ankaloop, and the runner clones the repo into
        # /home/user/workspace/repo before that finishes — a root-owned home
        # then fails the clone with "Permission denied".
        await handle.run(
            f"sudo mkdir -p {shlex.quote(AGENT_HOME)} && "
            f"sudo chown -R {GUEST_USER}:{GUEST_USER} {shlex.quote(AGENT_HOME)}",
            timeout=30,
        )
        if config_toml is not None:
            # The runtime script starts `anka serve` right away; give it a
            # config before that so it never runs on ankaloop's built-in
            # provider. push_profile rewrites it after create() returns.
            await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml", config_toml)
        await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH, log_path=RUNTIME_LOG)
        return handle

    async def connect(self, sandbox_id: str, *, timeout: float) -> LuxorSandbox:
        client = self._client()
        try:
            session = await client.get(sandbox_id)
        except Exception:
            await client.close()
            raise
        return LuxorSandbox(session, client=client)

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        client = self._client()
        try:
            session = await client.get(sandbox_id)
            if session.info.sticky:
                # A sticky session has no deadline to push back; unstick it
                # so the platform reaps it if the control plane never does.
                await session.update(sticky=False,
                                     max_duration=max(timeout, MIN_LIFETIME_SECONDS))
                return
            await session.extend(int(timeout))
        finally:
            await client.close()

    async def kill_id(self, sandbox_id: str) -> bool:
        client = self._client()
        try:
            session = await client.get(sandbox_id)
            await session.close()
            return True
        finally:
            await client.close()

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        """Live session IDs this instance owns that no thread points at.

        Only sessions whose metadata carries this control plane's instance id
        are candidates; another control plane sharing the workspace (or a
        legacy untagged session) is never swept. The SDK's ``SandboxInfo``
        drops the session's creation time, so the age comes from the proto the
        same ``ListWorkspaceSandboxes`` RPC returns (``client._rpc`` is the
        SDK's own transport). Without an age a session cannot be told from a
        create that is still in flight, so it is left for a later sweep instead
        of being terminated.
        """
        if not self._instance_id:
            return []
        client = self._client()
        cutoff = time.time() - min_age
        try:
            orphans: list[str] = []
            page_token = ""
            while True:
                req = pb.ListWorkspaceSandboxesRequest(
                    page_size=100, page_token=page_token, states=LIVE_STATES,
                )
                resp = await client._rpc.list_workspace_sandboxes(req)
                for session in resp.sessions:
                    if session.id in referenced or session.state not in LIVE_STATES:
                        continue
                    if not is_owner(session.metadata, self._instance_id):
                        continue
                    created = session.created_at.seconds if session.HasField("created_at") else 0
                    if not created or created > cutoff:
                        continue
                    orphans.append(session.id)
                page_token = resp.next_page_token
                if not page_token:
                    return orphans
        finally:
            await client.close()

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        killed = 0
        for sandbox_id in sandbox_ids:
            try:
                await self.kill_id(sandbox_id)
                killed += 1
            except SessionNotFoundError:
                killed += 1  # already gone, which is what we wanted
            except Exception as exc:
                logger.warning("luxor: terminating orphan %s failed: %r", sandbox_id, exc)
        return killed

    async def ping(self) -> str:
        client = self._client()
        try:
            identity = await client.who_am_i()
            names = ", ".join(w.name for w in identity.workspaces)
            return f"workspace(s): {names or identity.owner_id}"
        finally:
            await client.close()
