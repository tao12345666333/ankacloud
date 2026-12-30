"""Sandbox provider abstraction.

A provider creates and drives the sandbox that hosts one thread's ``anka
serve``. Two implementations exist (E2B, Luxor) and they differ: not every
runtime can pause, expose ports or inject credentials. The base classes below
therefore express what a handle supports instead of forcing every provider to
fake E2B's surface, and the control plane asks for capabilities (see
``catalog.py``) before using one.
"""

import shlex
from typing import Protocol, runtime_checkable


class Unsupported(Exception):
    """The provider cannot do this; the caller must have a fallback."""


class CommandResult:
    """Outcome of one command: (exit_code, stdout, stderr)."""

    __slots__ = ("exit_code", "stdout", "stderr")

    def __init__(self, exit_code: int, stdout: str = "", stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def __iter__(self):
        return iter((self.exit_code, self.stdout, self.stderr))

    def __repr__(self) -> str:
        return f"CommandResult(exit_code={self.exit_code}, stdout={self.stdout[:80]!r})"


class SandboxHandle:
    """A running (or paused) sandbox hosting an ``anka serve`` process.

    Capabilities a provider does not have raise ``Unsupported``; the control
    plane checks ``provider.capabilities`` and keeps a fallback for each.
    """

    #: ``catalog`` capability names this handle actually has.
    capabilities: frozenset[str] = frozenset()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def sandbox_id(self) -> str:
        raise NotImplementedError

    @property
    def agent_url(self) -> str | None:
        """Public HTTPS URL of the ankaloop server inside the sandbox.

        ``None`` when the provider only learns it from an exposure; the
        runner then calls ``expose(8080)`` and assigns the result here.
        """
        raise NotImplementedError

    @property
    def traffic_headers(self) -> dict[str, str]:
        """Extra HTTP headers required to reach ``agent_url``."""
        return {}

    def api_key_headers(self, api_key: str) -> dict[str, str]:
        """Headers that carry ``api_key`` for this provider's agent endpoint.

        Empty means the caller's ``Authorization: Bearer`` is enough. A
        provider whose preview proxy drops that header (Daytona) duplicates
        the key in a header the proxy forwards — ankaloop's server accepts
        ``X-API-Key`` as well.
        """
        return {}

    def traffic_headers_for(self, port: int) -> dict[str, str]:
        """Extra HTTP headers required to reach an exposed port.

        A provider whose ports carry per-port tokens overrides this; the
        default is the same headers as ``agent_url``.
        """
        return self.traffic_headers

    def api_key_headers(self, api_key: str) -> dict[str, str]:
        """Extra headers for authenticating to the agent API besides Authorization.

        A provider whose proxy consumes or strips the standard ``Authorization``
        header can repeat the key in one the agent server also accepts (anka
        serve reads ``X-API-Key``).
        """
        return {}

    @property
    def template(self) -> str | None:
        """What the sandbox was created from (recorded, for the UI)."""
        return None

    def url_for(self, port: int) -> str | None:
        """Public HTTPS URL of a sandbox port without asking the provider.

        Only a provider whose URL is derived from the sandbox id can answer
        this; ``None`` means the URL has to be asked for with ``expose``
        (the control plane's memory callback then keeps its configured URL).
        """
        return None

    def control_plane_url(self, port: int) -> str | None:
        """URL this sandbox uses to reach the control plane's port.

        Only a provider whose sandboxes run beside the control plane can
        answer (Docker: the container's own view of the host, or the control
        plane's container address). ``None`` means the sandbox has no special
        view and the configured memory URL applies instead.
        """
        return None

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        """Public HTTPS URL for a sandbox port (portal, §9.2).

        A provider that assigns a URL per exposure (Luxor) creates or reuses
        one here.
        """
        raise Unsupported(f"{type(self).__name__} cannot expose ports")

    async def wait_ready(self, timeout: float) -> None:
        """Wait until ``GET /api/v1/health`` inside the sandbox succeeds."""
        raise NotImplementedError

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None,
                  envs: dict[str, str] | None = None) -> CommandResult:
        """Run a shell command inside the sandbox."""
        raise NotImplementedError

    async def files_write(self, path: str, data: str | bytes) -> None:
        raise NotImplementedError

    async def files_read(self, path: str) -> str:
        """Read a file, raising FileNotFoundError only when the file is missing."""
        raise NotImplementedError

    async def _read_with_cat(self, path: str, *, sudo: bool = False) -> str:
        # shortcut: cat distinguishes missing and denied reads only in stderr, use errno when available.
        prefix = "sudo env " if sudo else ""
        result = await self.run(f"{prefix}LC_ALL=C cat -- {shlex.quote(path)}", timeout=60)
        if result.ok:
            return result.stdout
        error = result.stderr.strip()
        if error.startswith("cat:") and error.endswith(": No such file or directory"):
            raise FileNotFoundError(path)
        raise RuntimeError(f"reading {path} in {self.sandbox_id} failed: {error}")

    async def start_daemon(self, script: str, *, path: str, log_path: str,
                           envs: dict[str, str] | None = None) -> None:
        """Write ``script`` into the sandbox and start it in the background.

        The provider knows how its runtime starts a long-lived process (E2B
        runs it as the user in the background; Luxor needs root to create and
        own the home directory first, then drops to the unprivileged user).
        ``path`` is where the script is written, ``log_path`` its log, and
        ``envs`` the sandbox's variables — a provider with no create-time
        environment passes them here instead.
        """
        raise NotImplementedError

    async def pause(self) -> None:
        raise Unsupported(f"{type(self).__name__} cannot pause")

    async def kill(self) -> None:
        raise NotImplementedError


@runtime_checkable
class SandboxProvider(Protocol):
    #: ``catalog`` kind name.
    kind: str
    #: ``catalog`` capability names this provider has.
    capabilities: frozenset[str]

    def supports(self, capability: str) -> bool: ...

    async def create(self, *, envs: dict[str, str], timeout: float,
                     template: str | None = None, network: dict | None = None,
                     config_toml: str | None = None, vcpu: int | None = None,
                     ram_mb: int | None = None, bootstrap: bool | None = None,
                     ) -> SandboxHandle:
        """Create a sandbox.

        ``template`` None = the provider's configured default image.
        ``vcpu`` / ``ram_mb`` are machine size overrides; None = whatever the
        provider's default is. Only a provider with the ``sizing`` capability
        applies them (E2B fixes a sandbox's size when its template is built).
        ``network`` is provider-specific credential-injection rules; only a
        provider with ``network_rules`` uses it. ``bootstrap`` True = install
        and start ``anka serve`` after create (providers whose image has no
        runtime); None = the provider's configured default.
        """
        ...

    async def connect(self, sandbox_id: str, *, timeout: float) -> SandboxHandle: ...

    async def set_timeout(self, sandbox_id: str, *, timeout: float) -> None:
        """Extend the sandbox's remaining lifetime without connecting."""
        ...

    async def kill_id(self, sandbox_id: str) -> bool:
        """Kill a sandbox by ID without connecting (works for paused sandboxes)."""
        ...

    async def ping(self) -> str:
        """Check the credentials work; returns a short description of the account."""
        ...

    async def list_unreferenced(self, referenced: set[str], *,
                                min_age: float) -> list[str] | None:
        """Live sandbox IDs this control-plane instance owns, outside
        ``referenced`` and at least ``min_age`` seconds old — what the
        reconciler's orphan sweep terminates.

        Implementations must return only sandboxes tagged with this control
        plane's instance id (see ``instance.py``); legacy untagged sandboxes
        and other instances' sandboxes are never candidates, and a provider
        that cannot carry an instance tag must skip the sweep instead of
        listing account-wide. ``min_age`` protects a create that has not yet
        recorded its sandbox on the thread. ``None`` (the default) = the
        provider cannot enumerate its sandboxes, so the sweep skips it; a
        provider whose sandboxes outlive a lost control-plane row should
        implement it (Luxor does).
        """
        return None

    async def kill_all(self, sandbox_ids: list[str]) -> int:
        """Terminate each sandbox by ID, without connecting first.

        Returns how many were terminated; a sandbox that is already gone
        counts as done. Only meaningful for a provider with
        ``list_unreferenced``.
        """
        raise NotImplementedError
