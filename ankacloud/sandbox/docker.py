"""Docker implementation of the SandboxProvider protocol.

One thread = one container on the local Docker daemon, driven through the
``docker`` CLI (``DOCKER_HOST`` is honoured, so rootless Docker, Colima and a
remote daemon all work). The container is created with ``sleep infinity`` as
its command; ``wait_ready`` starts ``anka serve`` inside it, which leaves a
window for the control plane to write the thread's ``config.toml`` (LLM
provider, memory, MCP) before the server reads it.

Networking — a sandbox has to reach the control plane's Memory API, and the
control plane has to reach ``anka serve``:

- **Control plane in a container** (the compose stack): the sandbox joins the
  control plane's own Docker network and both sides address each other by
  container IP. Nothing is published to the host.
- **Control plane on the host**: the agent port is published on ``127.0.0.1``
  and the sandbox reaches the host as ``host.docker.internal`` (an explicit
  ``host-gateway`` entry is added to the container). That address only answers
  when the control plane listens on a non-loopback interface, so a host-run
  deployment needs ``ANKACLOUD_HOST=0.0.0.0`` — or an
  ``ANKACLOUD_MEMORY_PUBLIC_URL`` sandboxes can reach.

This is a local-development runtime: containers share the host kernel and the
Docker socket is root on that host. Use E2B, Luxor, Runta, GMI Cloud, InstaBox or Tensorlake
when the code being run is untrusted.
"""

import asyncio
import json
import logging
import secrets
import shlex
import socket
import time
from datetime import datetime
from pathlib import Path

import httpx

from .base import CommandResult, SandboxHandle, Unsupported
from .catalog import DOCKER as SPEC

logger = logging.getLogger(__name__)

AGENT_PORT = 8080
#: The agent's home inside the container; ankacloud writes the profile and the
#: session snapshot under it, and session cwd logic expects it.
AGENT_HOME = "/home/user"
RUNTIME_SCRIPT_PATH = f"{AGENT_HOME}/.ankacloud-runtime.sh"
RUNTIME_LOG = "/tmp/ankacloud-agent.log"
RUNTIME_PID = "/tmp/ankacloud-agent.pid"
#: Marks the containers this provider owns, so the orphan sweep only ever
#: touches sandboxes it created.
LABEL = "ankacloud.sandbox"
#: Scopes the orphan sweep to the control-plane instance that created a
#: container: another instance sharing the same Docker daemon must never sweep
#: it (legacy containers without this label are left alone).
INSTANCE_LABEL = f"{LABEL}.instance"
CONTAINER_PREFIX = "ankacloud-"
#: How long ``docker create``/``start`` may take: a first create may pull the
#: image, which is minutes on a slow connection.
CREATE_TIMEOUT = 900

# Starts `anka serve` in the foreground as the background command's process.
# The image's ankaloop is used when present (the provider's own image ships
# it); any other image gets it installed into a venv under the sandbox's home,
# the same way the E2B and Runta runtimes do.
RUNTIME_SCRIPT = f"""#!/usr/bin/env bash
set -euo pipefail
export HOME={AGENT_HOME}
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
mkdir -p "$HOME/.config/ankaloop"
echo $$ > {RUNTIME_PID}
if ! command -v anka >/dev/null 2>&1; then
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  VENV="$HOME/anka-venv"
  if [ ! -x "$VENV/bin/anka" ]; then
    uv venv "$VENV" --python 3.12
    uv pip install --python "$VENV/bin/python" ankaloop
  fi
  export PATH="$VENV/bin:$PATH"
fi
exec anka serve --host 0.0.0.0 --port {AGENT_PORT} -w "$HOME"
"""


async def _docker(*args: str, input: bytes | None = None, timeout: float = 120) -> CommandResult:
    """Run one ``docker`` CLI command and collect its output.

    Raising a ``RuntimeError`` for a missing CLI keeps that failure readable:
    it is the one setup problem every Docker user can hit, and an empty
    ``FileNotFoundError`` from a subprocess says nothing in the UI.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "the docker CLI is not installed or not on PATH; install Docker, or pick a "
            "sandbox provider that does not need it"
        ) from None
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"`docker {args[0]}` did not finish within {timeout:.0f}s") from None
    return CommandResult(
        proc.returncode if proc.returncode is not None else -1,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


def _in_container() -> bool:
    """Whether this process runs inside a container (the compose stack).

    Docker and Podman both leave a marker file; there is no cheaper or more
    reliable answer, and the alternative (comparing cgroup paths) is a guess.
    """
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


async def _self_container() -> str | None:
    """The control plane's own container id, or None when it runs on the host."""
    if not _in_container():
        return None
    hostname = socket.gethostname()
    result = await _docker("inspect", "--format", "{{.Id}}", hostname, timeout=30)
    return hostname if result.ok else None


def _bridge_networks(output: str) -> list[str]:
    """Network names from an inspect template, without host/none."""
    return [name for name in output.split() if name not in ("host", "none")]


async def _self_network() -> str | None:
    """The first bridge network of the control plane's own container."""
    own = await _self_container()
    if own is None:
        return None
    result = await _docker(
        "inspect", "--format",
        "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}", own, timeout=30,
    )
    networks = _bridge_networks(result.stdout) if result.ok else []
    return networks[0] if networks else None


async def _network_of(container: str) -> str | None:
    """The first bridge network a container is attached to."""
    result = await _docker(
        "inspect", "--format",
        "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}", container, timeout=30,
    )
    networks = _bridge_networks(result.stdout) if result.ok else []
    return networks[0] if networks else None


async def _control_plane_host(network: str) -> str:
    """The address a sandbox on ``network`` uses for the control plane.

    In a container the control plane is a sibling on that network, so its own
    IP is the direct route. On the host the sandbox gets there through the
    daemon's host gateway (added to every container as ``host.docker.internal``).
    """
    own = await _self_container()
    if own is not None:
        result = await _docker(
            "inspect", "--format",
            "{{with index .NetworkSettings.Networks " + json.dumps(network) + "}}{{.IPAddress}}{{end}}",
            own, timeout=30,
        )
        ip = result.stdout.strip()
        if result.ok and ip:
            return ip
    return "host.docker.internal"


async def _agent_url(container: str) -> str | None:
    """How the control plane reaches ``anka serve`` in this container.

    On the host the port is published to loopback (Docker Desktop cannot route
    to a bridge IP from the host); in a container the sandbox's IP on the
    shared network is the direct route.
    """
    if await _self_container() is None:
        published = await _docker("port", container, f"{AGENT_PORT}/tcp", timeout=30)
        for line in published.stdout.split():
            _host, _, port = line.rpartition(":")
            if port.isdigit():
                return f"http://127.0.0.1:{port}"
        return None
    result = await _docker(
        "inspect", "--format",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", container, timeout=30,
    )
    for ip in result.stdout.split():
        if ip:
            return f"http://{ip}:{AGENT_PORT}"
    return None


def _created_at(value: str) -> float | None:
    """Epoch seconds of ``docker ps``' CreatedAt ("2026-12-12 05:03:11 +0000 UTC")."""
    try:
        return datetime.strptime(" ".join(value.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


class DockerSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, name: str, *, image: str, agent_url: str | None,
                 control_plane_host: str) -> None:
        self._name = name
        self._image = image
        self._agent_url = agent_url
        self._control_plane_host = control_plane_host
        # Docker containers get the config before `anka serve` starts (the
        # runner writes it right after create), so the runner's post-create
        # write is the real one, like a provider without a bootstrap.
        self.used_bootstrap = False

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._name

    @property
    def agent_url(self) -> str | None:
        return self._agent_url

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        self._agent_url = value

    @property
    def template(self) -> str | None:
        return self._image

    def control_plane_url(self, port: int) -> str:
        return f"http://{self._control_plane_host}:{port}"

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        if port == AGENT_PORT and self._agent_url:
            return self._agent_url
        raise Unsupported(
            "the Docker provider publishes only the agent port, so a sandbox dev "
            "server is not reachable through /portal/; use a cloud provider when "
            "you need preview URLs"
        )

    async def wait_ready(self, timeout: float = 300) -> None:
        await self._ensure_runtime()
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    response = await client.get(f"{self._agent_url}/api/v1/health")
                if response.status_code < 500:
                    return
                last_error = f"HTTP {response.status_code}"
            except Exception as exc:  # not listening yet, or paused
                last_error = repr(exc)
            await asyncio.sleep(1)
        raise TimeoutError(
            f"anka serve not healthy after {timeout}s at {self._agent_url}: {last_error}"
            f"{await self._log_hint()}"
        )

    async def _log_hint(self) -> str:
        result = await self.run(f"tail -n 20 {RUNTIME_LOG} 2>/dev/null", timeout=15)
        tail = (result.stdout or result.stderr).strip()
        return f" — {RUNTIME_LOG}:\n{tail[-1500:]}" if tail else ""

    async def _ensure_runtime(self) -> None:
        """Start ``anka serve`` once; a resumed container is already running it."""
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                response = await client.get(f"{self._agent_url}/api/v1/health")
            if response.status_code < 500:
                return
        except Exception:
            pass
        alive = await self.run(f'kill -0 "$(cat {RUNTIME_PID} 2>/dev/null)" 2>/dev/null', timeout=15)
        if alive.ok:
            return  # started, still booting (or the container was just unpaused)
        await self.start_daemon(RUNTIME_SCRIPT, path=RUNTIME_SCRIPT_PATH, log_path=RUNTIME_LOG)

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        args = ["exec"]
        if cwd:
            args += ["-w", cwd]
        for key, value in (envs or {}).items():
            args += ["-e", f"{key}={value}"]
        args += [self._name, "sh", "-lc", cmd]
        return await _docker(*args, timeout=timeout)

    async def files_write(self, path: str, data: str | bytes) -> None:
        parent = path.rsplit("/", 1)[0]
        command = f"cat > {shlex.quote(path)}"
        if parent and parent != path:
            command = f"mkdir -p {shlex.quote(parent)} && {command}"
        payload = data.encode() if isinstance(data, str) else data
        result = await _docker("exec", "-i", self._name, "sh", "-c", command,
                              input=payload, timeout=120)
        if not result.ok:
            raise RuntimeError(f"writing {path} in {self._name} failed: {result.stderr.strip()}")

    async def files_read(self, path: str) -> str:
        return await self._read_with_cat(path)

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        args = ["exec", "-d"]
        for key, value in (envs or {}).items():
            args += ["-e", f"{key}={value}"]
        args += [self._name, "sh", "-c",
                 f"chmod +x {shlex.quote(path)} && exec bash {shlex.quote(path)} "
                 f"> {shlex.quote(log_path)} 2>&1"]
        result = await _docker(*args, timeout=30)
        if not result.ok:
            raise RuntimeError(f"starting the runtime in {self._name} failed: {result.stderr.strip()}")

    async def pause(self) -> None:
        result = await _docker("pause", self._name, timeout=120)
        if not result.ok:
            raise RuntimeError(f"docker pause failed: {result.stderr.strip()}")

    async def kill(self) -> None:
        await _docker("rm", "-f", self._name, timeout=120)


class DockerSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _image(self, template: str | None) -> str:
        return ((template or "").strip()
                or (self.settings.get("image") or "").strip()
                or SPEC.default_template)

    async def _network(self) -> str:
        configured = (self.settings.get("network") or "").strip()
        if configured:
            return configured
        mine = await _self_network()
        return mine or "bridge"

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None) -> DockerSandbox:
        image = self._image(template)
        network_name = await self._network()
        name = CONTAINER_PREFIX + secrets.token_hex(4)
        args = [
            "create", "--name", name,
            "--label", f"{LABEL}=1",
            # Reaps the agent's orphaned shell commands: the runtime's PID 1
            # only sleeps, so without an init they accumulate as zombies.
            "--init",
            "--network", network_name,
            # The sandbox reaches a host-run control plane at this name. When
            # both run in containers the control plane's own IP is used and
            # the entry is simply unused.
            "--add-host", "host.docker.internal:host-gateway",
            "--user", "root",
            "-w", AGENT_HOME,
            "-e", f"HOME={AGENT_HOME}",
        ]
        thread_id = envs.get("ANKACLOUD_THREAD_ID")
        if thread_id:
            args += ["--label", f"{LABEL}.thread={thread_id}"]
        if self._instance_id:
            args += ["--label", f"{INSTANCE_LABEL}={self._instance_id}"]
        if vcpu:
            args += ["--cpus", str(int(vcpu))]
        if ram_mb:
            args += ["--memory", f"{int(ram_mb)}m"]
        # A host-run control plane cannot route to a bridge IP (macOS), so the
        # agent port is published on loopback; in a container both sides use
        # the shared network and nothing is exposed to the host.
        if await _self_container() is None:
            args += ["-p", f"127.0.0.1::{AGENT_PORT}"]
        for key, value in envs.items():
            args += ["-e", f"{key}={value}"]
        args += [image, "sleep", "infinity"]

        created = await _docker(*args, timeout=CREATE_TIMEOUT)
        if not created.ok:
            raise RuntimeError(
                f"docker create failed for image {image}: {created.stderr.strip()[-1500:]}"
            )
        started = await _docker("start", name, timeout=300)
        if not started.ok:
            await _docker("rm", "-f", name, timeout=60)
            raise RuntimeError(f"starting sandbox {name} failed: {started.stderr.strip()[-1500:]}")

        agent_url = await _agent_url(name)
        if agent_url is None:
            await _docker("rm", "-f", name, timeout=60)
            raise RuntimeError(
                f"sandbox {name} has no reachable agent address: give its image a bridge "
                "network (the provider's network setting), or run the control plane in a "
                "container on the same network"
            )
        return DockerSandbox(
            name, image=image, agent_url=agent_url,
            control_plane_host=await _control_plane_host(network_name),
        )

    async def connect(self, sandbox_id: str, *, timeout: float) -> DockerSandbox:
        state = await _docker("inspect", "--format", "{{.State.Status}}", sandbox_id, timeout=60)
        if not state.ok:
            raise RuntimeError(f"sandbox {sandbox_id} not found: {state.stderr.strip()}")
        status = state.stdout.strip()
        if status == "paused":
            unpaused = await _docker("unpause", sandbox_id, timeout=120)
            if not unpaused.ok:
                raise RuntimeError(f"could not resume sandbox {sandbox_id}: {unpaused.stderr.strip()}")
        elif status != "running":
            started = await _docker("start", sandbox_id, timeout=120)
            if not started.ok:
                raise RuntimeError(f"could not start sandbox {sandbox_id}: {started.stderr.strip()}")
        image = await _docker("inspect", "--format", "{{.Config.Image}}", sandbox_id, timeout=30)
        # The container's own networks, not the current setting: a provider
        # edit must not move a sandbox that already exists.
        network = await _network_of(sandbox_id) or await self._network()
        agent_url = await _agent_url(sandbox_id)
        if agent_url is None:
            raise RuntimeError(f"sandbox {sandbox_id} has no reachable agent address")
        return DockerSandbox(
            sandbox_id, image=image.stdout.strip() or SPEC.default_template,
            agent_url=agent_url, control_plane_host=await _control_plane_host(network),
        )

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """A container has no expiry: the reconciler's idle pause/kill bounds it."""

    async def kill_id(self, sandbox_id: str) -> bool:
        result = await _docker("rm", "-f", sandbox_id, timeout=120)
        if result.ok or "No such container" in result.stderr:
            # Already gone counts as done, like the other providers.
            return True
        raise RuntimeError(f"docker rm failed for {sandbox_id}: {result.stderr.strip()}")

    async def ping(self) -> str:
        version = await _docker("info", "--format", "{{.ServerVersion}}", timeout=30)
        if not version.ok:
            raise RuntimeError(version.stderr.strip() or "the Docker daemon is not reachable")
        containers = await _docker("ps", "-aq", "--filter", f"label={LABEL}=1", timeout=30)
        count = len(containers.stdout.split()) if containers.ok else 0
        return f"Docker {version.stdout.strip()} — {count} sandbox container(s)"

    async def list_unreferenced(self, referenced: set[str], *, min_age: float) -> list[str]:
        if not self._instance_id:
            return []
        result = await _docker(
            "ps", "-a",
            "--filter", f"label={LABEL}=1",
            "--filter", f"label={INSTANCE_LABEL}={self._instance_id}",
            "--format", "{{.Names}}\t{{.CreatedAt}}", timeout=30,
        )
        if not result.ok:
            raise RuntimeError(f"listing sandbox containers failed: {result.stderr.strip()}")
        cutoff = time.time() - min_age
        orphans = []
        for line in result.stdout.splitlines():
            name, _, created = line.partition("\t")
            if not name or name in referenced:
                continue
            created_at = _created_at(created)
            # A create that has not recorded its container yet must survive;
            # an unparsable age is treated the same way rather than killed.
            if created_at is not None and created_at <= cutoff:
                orphans.append(name)
        return orphans

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        killed = 0
        for sandbox_id in sandbox_ids:
            try:
                if await self.kill_id(sandbox_id):
                    killed += 1
            except Exception as exc:
                logger.warning("failed to remove sandbox container %s: %r", sandbox_id, exc)
        return killed
