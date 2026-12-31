"""Runta implementation of the SandboxProvider protocol.

A Runta runtime is an Ubuntu VM whose commands run as **root** by default
(``HOME=/root``), with a lean base image: python3, git, rg, curl and apt are
there, but not uv, node, jq or a compiler. The agent's layout assumes
``/home/user``, and ``anka serve`` is only ever reached over HTTP, so the
runtime script creates that home and installs ankaloop into a venv under it
before exec'ing ``anka serve``.

Verified against the live API:

- a process started with its stdio detached keeps running after the exec
  stream closes, and it **survives pause/resume** (an ``http.server`` still
  answered on the published URL after a pause/resume cycle)
- exec while the runtime is paused fails with HTTP 409, so a resume has to
  happen first — the reconciler pauses only idle sandboxes, exactly like E2B
- an ingress spec fixes the port at create time; the URL is
  ``https://<port>-<runtime id>.runta.dev`` with no token
- the egress policy takes about 4 seconds to take effect inside the guest
"""

import asyncio
import shlex
import time

from runta import ApiError, AsyncRunta, EgressMode, EgressPolicy, IngressSpec

from .base import CommandResult, SandboxHandle, Unsupported
from .catalog import RUNTA as SPEC

AGENT_HOME = "/home/user"
VENV_DIR = "/home/user/anka-venv"
RUNTIME_SCRIPT_PATH = "/home/user/.ankacloud-runtime.sh"
RUNTIME_LOG = "/tmp/ankacloud-bootstrap.log"

# Runta hands out a bare Ubuntu 24.04: python3 and curl exist, uv does not.
# Install uv into the venv's own directory so nothing depends on $PATH.
RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$HOME/.config/ankaloop" "$HOME/.local/bin"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
VENV={VENV_DIR}
if [ ! -x "$VENV/bin/anka" ]; then
  "$HOME/.local/bin/uv" venv "$VENV" --python 3.12
  "$HOME/.local/bin/uv" pip install --python "$VENV/bin/python" ankaloop
fi
cd "$HOME"
exec "$VENV/bin/anka" serve --host 0.0.0.0 --port 8080 -w "$HOME" \\
  --api-key "${{ANKA_API_KEY:-}}"
"""


def _status(value) -> str:
    """The plain status string of a ``RuntimeStatus`` (or a plain string)."""
    return str(getattr(value, "value", value))


def _ingress_url(runtime_id: str, port: int) -> str:
    """The public URL of an ingress spec (no token; the pattern is documented)."""
    return f"https://{port}-{runtime_id}.runta.dev"


class RuntaSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, runtime, *, client: AsyncRunta, image: str | None = None,
                 ingress_ports: tuple[int, ...] = ()) -> None:
        self._runtime = runtime
        self._client = client
        self._image = image
        self._ingress = set(ingress_ports)
        self._agent_url: str | None = (
            _ingress_url(runtime.id, 8080) if 8080 in self._ingress else None
        )

    @property
    def agent_url(self) -> str | None:
        return self._agent_url

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        self._agent_url = value

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._runtime.id

    @property
    def template(self) -> str | None:
        return self._image

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Runta fixes published ports when the runtime is created."""
        if port not in self._ingress:
            raise Unsupported(
                f"port {port} is not published: Runta ingress specs are fixed at "
                "create time (set the image/ports setting on the provider)"
            )
        return _ingress_url(self._runtime.id, port)

    def url_for(self, port: int) -> str | None:
        return _ingress_url(self._runtime.id, port) if port in self._ingress else None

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
        try:
            result = await self._runtime.exec(
                ["sh", "-lc", cmd], cwd=cwd, env=envs, timeout=max(1, int(timeout)),
            )
        except Exception as exc:  # paused runtime, timeout, transport
            raise RuntimeError(f"runta exec failed: {type(exc).__name__}: {exc}") from exc
        return CommandResult(result.exit_code, result.stdout_text, result.stderr_text)

    async def files_write(self, path: str, data: str | bytes) -> None:
        parent = path.rsplit("/", 1)[0]
        if parent and parent != path:
            await self.run(f"mkdir -p {shlex.quote(parent)}", timeout=30)
        payload = data.encode() if isinstance(data, str) else data
        await self._runtime.files.write(path, payload)

    async def files_read(self, path: str) -> str:
        try:
            content = await self._runtime.files.read(path)
        except ApiError as exc:
            if exc.status_code == 404:
                raise FileNotFoundError(path) from exc
            raise
        return content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        # The runtime is root and the exec stream closes when the command's
        # stdio does, so the daemon has to detach its own streams; a paused
        # runtime keeps it running (verified against the live API).
        #
        # Runta has no create-time environment: the sandbox's variables are
        # handed to this one exec, so the daemon (and everything it starts)
        # inherits them.
        await self.run(
            f"chmod +x {shlex.quote(path)} && "
            f"setsid nohup bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1 </dev/null &",
            timeout=60,
            envs=envs,
        )

    async def pause(self) -> None:
        await self._runtime.pause()

    async def kill(self) -> None:
        await self._runtime.delete()


class RuntaSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _client(self) -> AsyncRunta:
        return AsyncRunta(
            token=self.settings["api_key"],
            endpoint=(self.settings.get("base_url") or "").strip() or None,
        )

    def _ingress_ports(self) -> tuple[int, ...]:
        raw = (self.settings.get("ingress_ports") or "8080").replace(" ", "")
        ports = []
        for part in raw.split(","):
            if part.isdigit() and 0 < int(part) < 65536:
                ports.append(int(part))
        # 8080 is the agent's own port: without it the control plane could not
        # reach `anka serve`, so it is always published.
        return tuple(dict.fromkeys([8080, *ports]))

    def _size(self, vcpu: int | None, ram_mb: int | None) -> tuple[int, int]:
        cpu = int(self.settings.get("vcpus") or 2) if vcpu is None else int(vcpu)
        mem = int(self.settings.get("memory_mib") or 4096) if ram_mb is None else int(ram_mb)
        return max(1, cpu), max(1024, mem)

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None) -> RuntaSandbox:
        client = self._client()
        cpu, mem = self._size(vcpu, ram_mb)
        ports = self._ingress_ports()
        try:
            runtime = await client.runtimes.create(
                name=f"ankacloud-{time.strftime('%H%M%S')}",
                vcpus=cpu,
                memory_mib=mem,
                ingress_specs=[IngressSpec(protocol="https", runtime_port=p) for p in ports],
                # The control plane bounds a sandbox itself (the reconciler
                # extends it while a turn runs), like E2B's timeout.
                auto_shutdown_after_secs=max(60, int(timeout)),
                wait=True,
                timeout=300,
            )
        except Exception:
            await client.close()
            raise
        handle = RuntaSandbox(runtime, client=client, image=template, ingress_ports=ports)
        if config_toml is not None:
            # The runtime script starts `anka serve` immediately; write the
            # config first so it never runs on ankaloop's built-in provider.
            await handle.files_write(f"{AGENT_HOME}/.config/ankaloop/config.toml", config_toml)
        await handle.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH,
                                  log_path=RUNTIME_LOG, envs=envs)
        return handle

    async def connect(self, sandbox_id: str, *, timeout: float) -> RuntaSandbox:
        client = self._client()
        try:
            runtime = await client.runtimes.get(sandbox_id)
        except Exception:
            await client.close()
            raise
        info = await runtime.refresh_info()
        ports = tuple(spec.runtime_port for spec in (info.ingress_specs or ()))
        if _status(info.status) != "running":
            # A paused runtime rejects exec with HTTP 409, so resume and wait
            # for RUNNING here: connect() is documented to hand back a usable
            # sandbox, and the caller's next call is wait_ready (an exec).
            await runtime.resume(wait=True, timeout=timeout)
        return RuntaSandbox(runtime, client=client, ingress_ports=ports or (8080,))

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Push the running-session limit out (no connect, no resume).

        Runta has no "extend by N seconds": the policy is an absolute limit
        measured from the last start, so saving it resets that clock. The
        reconciler calls this while a turn runs, which is what keeps a long
        turn from being shut down underneath the agent.
        """
        client = self._client()
        try:
            runtime = await client.runtimes.get(sandbox_id)
            await runtime.update_timeout_policies(
                auto_shutdown_after_secs=max(60, int(timeout)),
            )
        finally:
            await client.close()

    async def kill_id(self, sandbox_id: str) -> bool:
        client = self._client()
        try:
            runtime = await client.runtimes.get(sandbox_id)
            await runtime.delete()
            return True
        finally:
            await client.close()

    async def ping(self) -> str:
        client = self._client()
        try:
            runtimes = await client.runtimes.list()
            return f"{len(runtimes)} runtime(s) in the organization"
        finally:
            await client.close()
