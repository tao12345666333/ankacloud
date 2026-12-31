"""E2B implementation of the SandboxProvider protocol.

``create`` starts from the configured template (or E2B's base image) and
installs ankaloop at runtime with a bootstrap script started in the
background — unless the provider is told the template's own start command
already runs ``anka serve``. Two reasons the bootstrap is the default even
with a template:

- a template's start process does not receive the ``envs`` given to
  ``create`` (verified on E2B Cloud), and ankacloud hands each sandbox its own
  ``ANKA_API_KEY`` there — an ``anka serve`` baked into a start command would
  come up unauthenticated;
- the toolchain-only image (``deploy/template/build.py``) fixes the machine
  size (E2B has no per-create size) but installs no runtime.
"""

import asyncio
import shlex
import time

from e2b import AsyncSandbox
from e2b.sandbox.commands.command_handle import CommandExitException

try:
    from e2b import FileNotFoundException
except ImportError:  # Older SDKs use a single exception for missing resources.
    from e2b import NotFoundException as FileNotFoundException

from .base import CommandResult, SandboxHandle
from .catalog import E2B as SPEC

#: What older control planes wrote into a provider row's ``template`` setting
#: as the catalog default. It was never a real E2B template: it only meant
#: "no custom template, use the base image + bootstrap", which is now spelled
#: by an empty value.
LEGACY_DEFAULT_TEMPLATE = "ankacloud-agent"

BOOTSTRAP_PATH = "/opt/ankacloud-bootstrap.sh"
BOOTSTRAP_LOG = "/tmp/ankacloud-bootstrap.log"

# Installs uv + ankaloop into a venv, then execs `anka serve` in the
# foreground (as the background command's process). Env vars such as
# ANKA_API_KEY / OPENAI_API_KEY are injected by the provider at create time.
BOOTSTRAP_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
export HOME="${HOME:-/home/user}"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
VENV=/home/user/anka-venv
if [ ! -x "$VENV/bin/anka" ]; then
  uv venv "$VENV" --python 3.12
  uv pip install --python "$VENV/bin/python" ankaloop
fi
exec "$VENV/bin/anka" serve --host 0.0.0.0 --port 8080 -w /home/user
"""


class E2BSandbox(SandboxHandle):
    capabilities = SPEC.capabilities

    def __init__(self, sandbox: AsyncSandbox, *, used_bootstrap: bool, bootstrap_task=None,
                 template: str | None = None, vcpu: int | None = None,
                 ram_mb: int | None = None) -> None:
        self._sandbox = sandbox
        self.used_bootstrap = used_bootstrap
        self._bootstrap_task = bootstrap_task
        # What create() was asked for. vcpu/ram_mb are only informative here:
        # E2B sizes a sandbox at template build time.
        self._template = template
        self.vcpu = vcpu
        self.ram_mb = ram_mb

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        return self._sandbox.sandbox_id

    @property
    def agent_url(self) -> str:
        return f"https://{self._sandbox.get_host(8080)}"

    @agent_url.setter
    def agent_url(self, value: str | None) -> None:
        pass  # derived from the sandbox id; nothing to remember

    @property
    def template(self) -> str | None:
        return self._template

    def url_for(self, port: int) -> str:
        return f"https://{self._sandbox.get_host(port)}"

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        return self.url_for(port)

    @property
    def traffic_headers(self) -> dict[str, str]:
        token = self._sandbox.traffic_access_token
        if token:
            return {"e2b-traffic-access-token": token}
        return {}

    async def wait_ready(self, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        last_error: str = ""
        while time.monotonic() < deadline:
            try:
                async with asyncio.timeout(10):
                    proc = await self._sandbox.commands.run(
                        "curl -fs -m 5 localhost:8080/api/v1/health",
                        timeout=15,
                    )
                if proc.exit_code == 0:
                    return
                last_error = f"exit={proc.exit_code} stderr={proc.stderr!r}"
            except Exception as exc:  # sandbox not reachable yet
                last_error = repr(exc)
            await asyncio.sleep(3)
        raise TimeoutError(f"anka serve not healthy after {timeout}s: {last_error}"
                           f"{self._unready_hint()}")

    def _unready_hint(self) -> str:
        """Where to look when nothing answers on the agent port.

        A sandbox created without the bootstrap has no runtime unless its
        template really starts one — the setting a user is most likely to
        have turned on by mistake, since a toolchain-only image (such as
        ``deploy/template/build.py``'s) does not start ``anka serve``.
        """
        if self.used_bootstrap:
            return f" — the bootstrap log is {BOOTSTRAP_LOG}"
        return (" — this sandbox was not bootstrapped: its provider says the template's start "
                "command already runs `anka serve`. If it does not, turn off “Template starts "
                "`anka serve` itself” in the sandbox provider settings")

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        try:
            proc = await self._sandbox.commands.run(cmd, timeout=timeout, cwd=cwd, envs=envs)
        except CommandExitException as exc:
            return CommandResult(exc.exit_code, exc.stdout or "", exc.stderr or "")
        return CommandResult(proc.exit_code, proc.stdout, proc.stderr)

    async def files_write(self, path: str, data: str | bytes) -> None:
        parent = path.rsplit("/", 1)[0]
        if parent and parent != path:
            await self.run(f"mkdir -p {shlex.quote(parent)}", timeout=15)
        await self._sandbox.files.write(path, data)

    async def files_read(self, path: str) -> str:
        try:
            content = await self._sandbox.files.read(path)
        except FileNotFoundException as exc:
            raise FileNotFoundError(path) from exc
        return content.decode("utf-8", "replace") if isinstance(content, bytes) else content

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        await self.files_write(path, script)
        await self._sandbox.commands.run(
            f"bash {shlex.quote(path)} > {shlex.quote(log_path)} 2>&1",
            # E2B already injected envs at create time; passing them again is
            # harmless and keeps one signature for every provider.
            envs=envs or None,
            background=True,
            # The SDK turns this into the process-stream RPC deadline
            # (connectrpc wraps the whole stream in asyncio.timeout), and
            # the deadline's expiry cancels the task that opened the
            # stream — i.e. the running turn, ~60s after creation. 0 =
            # no deadline; the sandbox timeout bounds the process.
            timeout=0,
        )

    async def pause(self) -> None:
        await self._sandbox.pause()

    async def kill(self) -> None:
        await self._sandbox.kill()


class E2BSandboxProvider:
    kind = SPEC.kind
    capabilities = SPEC.capabilities

    def __init__(self, settings: dict, *, instance_id: str = "") -> None:
        self.settings = settings
        self._instance_id = (instance_id or "").strip()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _opts(self) -> dict:
        opts: dict = {}
        if self.settings.get("domain"):
            opts["domain"] = self.settings["domain"]
        if (self.settings.get("api_key") or "").strip():
            # The e2b SDK otherwise falls back to the process env's
            # E2B_API_KEY; a stored key wins per call, an empty one leaves
            # the env fallback in place (same convention as available()).
            opts["api_key"] = self.settings["api_key"].strip()
        return opts

    def default_template(self) -> str | None:
        """The template every sandbox starts from (None = E2B's base image).

        A set template always applies: it is the image (machine size,
        toolchain), and whether it also starts ``anka serve`` is the separate
        question ``self_starting`` answers.

        A row saved by an older control plane may still carry the catalog's
        old default (``ankacloud-agent``). That was never a real template —
        the value only meant "no custom template" — so it reads as empty here;
        sending it to create is what 404'd on accounts without such a template.
        """
        template = (self.settings.get("template") or "").strip()
        if template == LEGACY_DEFAULT_TEMPLATE:
            template = ""
        return template or None

    def self_starting(self) -> bool:
        """Whether the configured template's start command already runs ``anka serve``.

        Stored as a ``"0"``/``"1"`` string (see ``_clean_settings``), so a bare
        truthiness check would take ``"0"`` for ON.
        """
        return (self.settings.get("use_custom_template") in ("1", True)
                and self.default_template() is not None)

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> E2BSandbox:
        # ``template`` None = the provider's configured default (the runner
        # passes a project's template only when it has one).
        template = template if template is not None else self.default_template()
        # The provider's statement about who starts ankaloop is not affected by
        # a project template: the control plane passes ``bootstrap``
        # explicitly (see SandboxProvider.create).
        if bootstrap is None:
            bootstrap = not self.self_starting()
        kwargs: dict = {
            "timeout": int(timeout),
            "envs": envs,
            **self._opts(),
        }
        if template:
            kwargs["template"] = template
        if network:
            kwargs["network"] = network
        sandbox = await AsyncSandbox.create(**kwargs)

        if bootstrap:
            # Install + start ankaloop at runtime: the base image has no
            # runtime, and a template's start command cannot see the envs
            # (ANKA_API_KEY) this create handed the sandbox.
            await sandbox.files.write(BOOTSTRAP_PATH, BOOTSTRAP_SCRIPT)
            # Written before anka serve starts so it never runs on ankaloop's
            # built-in provider; push_profile rewrites the same content later.
            # (A self-starting template has no such window: the runner writes
            # the real config once it knows the sandbox's memory URL.)
            await sandbox.files.write("/home/user/.config/ankaloop/config.toml",
                                      config_toml or "")
            proc = await sandbox.commands.run(
                f"bash {shlex.quote(BOOTSTRAP_PATH)} > {BOOTSTRAP_LOG} 2>&1",
                envs=envs,
                background=True,
                timeout=0,
            )
            return E2BSandbox(sandbox, used_bootstrap=True, bootstrap_task=proc,
                              template=template, vcpu=vcpu, ram_mb=ram_mb)
        return E2BSandbox(sandbox, used_bootstrap=False,
                          template=template, vcpu=vcpu, ram_mb=ram_mb)

    async def connect(self, sandbox_id: str, *, timeout: float) -> E2BSandbox:
        sandbox = await AsyncSandbox.connect(sandbox_id, timeout=int(timeout), **self._opts())
        return E2BSandbox(sandbox, used_bootstrap=False)

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        await AsyncSandbox.set_timeout(sandbox_id, int(timeout), **self._opts())

    async def kill_id(self, sandbox_id: str) -> bool:
        return await AsyncSandbox.kill(sandbox_id, **self._opts())

    async def ping(self) -> str:
        # e2b 2.x: list() returns a lazy AsyncSandboxPaginator, not a
        # coroutine — count every page.
        paginator = AsyncSandbox.list(**self._opts())
        total = 0
        while paginator.has_next:
            total += len(await paginator.next_items())
        return f"{total} sandbox(es) in the account"

    async def templates(self) -> list[dict]:
        """The account's templates, ready for the Web UI's template picker.

        Each entry carries the machine size the template was *built* with —
        the only size an E2B sandbox can have (``create`` takes none). Built
        templates come first; an in-flight build is listed but cannot be
        chosen until it finishes.
        """
        from e2b.api.client.api.templates import get_templates
        from e2b.api.client_async import get_api_client
        from e2b.connection_config import ConnectionConfig

        # _opts() carries api_key / domain, the same fields AsyncSandbox.create
        # takes, so a stored key and a self-hosted domain apply here too.
        api_client = get_api_client(ConnectionConfig(**self._opts()))
        response = await get_templates.asyncio_detailed(client=api_client)
        if response.status_code >= 300 or response.parsed is None:
            raise RuntimeError(f"listing templates failed (HTTP {response.status_code})")
        out = [{
            "id": t.template_id,
            "name": (t.aliases or [None])[0] or t.template_id,
            # The namespace-qualified name is the same template; the picker
            # stores the short alias, which create() resolves too.
            "names": list(t.names or []),
            "cpu": t.cpu_count,
            "memory_mb": t.memory_mb,
            "build_status": str(getattr(t.build_status, "value", t.build_status)),
        } for t in response.parsed]
        out.sort(key=lambda t: (t["build_status"] != "ready", t["name"]))
        return out

    async def template_size(self, name: str) -> dict | None:
        """``{"cpu", "memory_mb"}`` of a template, or None when it is unknown.

        ``name`` may be the alias (``ankacloud-v1``), the namespace-qualified
        name (``owner/ankacloud-v1``) or the template id; all three are what
        E2B's create accepts. Resolving is best effort: an unreachable API
        must not fail a save.
        """
        wanted = (name or "").strip()
        if not wanted:
            return None
        for t in await self.templates():
            if wanted in (t["name"], t["id"], *t["names"]):
                return {"cpu": t["cpu"], "memory_mb": t["memory_mb"]}
        return None
