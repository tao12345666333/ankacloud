"""Shared fixtures: fake sandbox provider / runner, temp store."""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


_TEST_XDG = None


def pytest_configure():
    # Tests import the app at collection time. Do not inherit a sandbox's HTTP
    # memory profile or the host's LLM credentials into that process.
    global _TEST_XDG
    _TEST_XDG = tempfile.TemporaryDirectory(prefix="ankacloud-test-xdg-")
    os.environ["XDG_CONFIG_HOME"] = _TEST_XDG.name
    for name in ("OR_KEY", "OPENAI_API_KEY", "OR_URL", "ANKA_OPENAI_BASE",
                 "ANKA_CHAT_MODEL", "ANKA_API_TYPE", "ANKA_REASONING_EFFORT"):
        os.environ.pop(name, None)


class FakeSandbox:
    capabilities = frozenset({"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
                              "resize", "templates", "network_rules"})

    def __init__(self, sandbox_id: str = "sbx-1"):
        self.sandbox_id = sandbox_id
        self.agent_url = "https://fake.example"
        self.traffic_headers = {}
        # What the handle was created from (the provider's default when create
        # was asked for none), as the real handles report it.
        self.template = None
        self.files: dict[str, str] = {}
        self.commands: list[dict] = []  # {cmd, cwd}
        self.paused = False
        self.killed = False

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def url_for(self, port: int) -> str:
        return f"https://{port}-fake.example"

    async def expose(self, port: int, *, ttl: float = 3600) -> str:
        return self.url_for(port)

    async def wait_ready(self, timeout: float = 30) -> None:
        pass

    async def run(self, cmd: str, *, timeout: float = 60, cwd: str | None = None, envs=None):
        self.commands.append({"cmd": cmd, "cwd": cwd})
        return 0, "", ""

    async def files_write(self, path: str, data) -> None:
        # Binary writes (the profile tar) stay bytes, like the real SDK.
        self.files[path] = data
        if path.endswith("/config.toml") and getattr(self, "provider", None) is not None:
            self.provider.last_config_toml = data

    async def files_read(self, path: str) -> str:
        return self.files[path]

    async def wait_ready(self, timeout: float = 30) -> None:
        pass

    async def pause(self) -> None:
        self.paused = True

    async def kill(self) -> None:
        self.killed = True

    async def start_daemon(self, script: str, *, path: str, log_path: str) -> None:
        self.files[path] = script


class FakeProvider:
    """In-memory SandboxProvider: create always succeeds, connect fails on lost."""

    kind = "fake"
    capabilities = FakeSandbox.capabilities

    def __init__(self):
        self.sandbox = FakeSandbox()
        self.lost = False
        self.create_count = 0
        self.last_envs = None
        self.last_network = None
        self.last_template = None
        # The runner renders the sandbox config after create() (the memory URL
        # can depend on the sandbox host), so it is recorded here, not in create().
        self.last_config_toml = None
        # The template create() falls back to when asked for none — E2B's
        # provider default. The handle reports it as what it was built from.
        self.default_template = None
        self.last_vcpu = None
        self.last_ram_mb = None
        self.last_create_timeout = None
        self.last_set_timeout = None

    async def create(self, *, envs, timeout, template=None, network=None, config_toml=None,
                     vcpu=None, ram_mb=None, bootstrap=None):
        self.create_count += 1
        self.last_config_toml = config_toml
        self.last_envs = envs
        self.last_network = network
        self.last_template = template
        self.last_vcpu = vcpu
        self.last_ram_mb = ram_mb
        self.last_create_timeout = timeout
        self.sandbox = FakeSandbox(f"sbx-{self.create_count}")
        self.sandbox.template = template if template is not None else self.default_template
        self.sandbox.provider = self
        self.lost = False
        return self.sandbox

    async def connect(self, sandbox_id: str, *, timeout):
        if self.lost:
            raise RuntimeError("sandbox not found")
        return self.sandbox

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    async def set_timeout(self, sandbox_id: str, *, timeout) -> None:
        self.last_set_timeout = timeout

    async def kill_id(self, sandbox_id: str) -> bool:
        return True

    async def ping(self) -> str:
        return "fake"

    def for_thread(self, thread, project=None):
        return self

    def resolve(self, project=None):
        return {"id": None, "name": "fake", "kind": self.kind}

    def size_default(self, provider=None):
        return 2, 2048


class FakeProviderService:
    """Stands in for SandboxProviderService: one fake provider for every thread.

    It is also the provider itself (create/connect/...), so tests written
    before providers were per thread keep passing it to AgentRunner.
    """

    def __init__(self, provider: FakeProvider | None = None):
        self.provider = provider or FakeProvider()
        self.kind = self.provider.kind
        self.capabilities = self.provider.capabilities

    def __getattr__(self, name):
        # create / connect / set_timeout / kill_id / supports / ping
        return getattr(self.provider, name)

    def for_thread(self, thread, project=None):
        return self.provider

    def resolve(self, project=None):
        return {"id": None, "name": "fake", "kind": "fake"}

    def available(self) -> bool:
        return True

    def size_default(self, provider=None):
        return self.provider.size_default(provider)


class FakeRunner:
    """AgentRunner double: replays scripted frames per send."""

    def __init__(self, store=None):
        self.provider = FakeProvider()
        self.scripts: list[list[dict]] = []
        self.prompt_calls: list[tuple[dict, str]] = []
        self.attachment_writes: list[tuple[str, list[dict], dict[str, str]]] = []
        self.backups: list[str] = []
        self.recover_results: list[dict | None | BaseException] = []
        self.recover_calls: list[str] = []
        self.timeline_events: list[dict] = []
        self.steer_calls: list[tuple[str, str]] = []
        self.steer_result: bool | Exception = True
        self.store = store

    async def _update(self, thread: dict, **fields) -> None:
        if self.store is not None:
            self.store.update_thread(thread["id"], **fields)
            thread.update(fields)

    async def ensure_ready(self, thread):
        return self.provider.sandbox, "key"

    async def prepare_attachments(self, thread, attachments):
        paths = {
            att["id"]: f"/home/user/.ankacloud/attachments/{att['id']}-{att['name']}"
            for att in attachments
        }
        self.attachment_writes.append((thread["id"], list(attachments), paths))
        return paths

    async def prompt(self, thread, text):
        self.prompt_calls.append((thread, text))
        for frame in self.scripts.pop(0):
            yield frame

    async def recover_turn(self, thread, turn_id, *, allow_create=True):
        self.recover_calls.append(turn_id)
        if allow_create:
            await self.ensure_ready(thread)
        if self.recover_results:
            result = self.recover_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return None

    async def timeline(self, thread, *, limit=1000):
        return self.timeline_events

    async def cancel(self, thread, *, force=False) -> None:
        pass

    async def steer(self, thread, text) -> bool:
        self.steer_calls.append((thread["id"], text))
        if isinstance(self.steer_result, Exception):
            raise self.steer_result
        return self.steer_result

    async def backup_session(self, thread) -> str | None:
        self.backups.append(thread["id"])
        return None

    async def pause(self, thread) -> None:
        await self._update(thread, sandbox_state="paused")

    async def extend_timeout(self, thread) -> None:
        self.timeouts = getattr(self, "timeouts", [])
        self.timeouts.append(thread["id"])

    async def can_pause(self, thread) -> bool:
        return self.provider.supports("pause")

    async def kill_id(self, thread) -> None:
        self.killed_ids = getattr(self, "killed_ids", [])
        self.killed_ids.append(thread["id"])
        await self._update(thread, sandbox_state="killed", sandbox_id=None, sandbox_api_key=None)

    async def kill(self, thread) -> None:
        await self.provider.connect("x", timeout=1)
        await self.provider.sandbox.kill()
        await self._update(thread, sandbox_state="killed")


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    from ankacloud.config import Config

    return Config()


@pytest.fixture
def store(config):
    from ankacloud.store import Store

    s = Store(config.db_path)
    yield s
    s.close()


@pytest.fixture
def service(config, store):
    from ankacloud.events import EventBus
    from ankacloud.threads import ThreadService

    runner = FakeRunner(store=store)
    svc = ThreadService(config, store, EventBus(store), runner)
    svc.runner = runner
    return svc