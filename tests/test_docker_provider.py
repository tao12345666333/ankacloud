"""Docker sandbox provider: CLI arguments, networking, and the keyless catalog entry."""

import httpx
import pytest

import ankacloud.sandbox.docker as docker_module
from ankacloud.sandbox.base import CommandResult, Unsupported
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.docker import DockerSandboxProvider
from ankacloud.sandbox.providers import SandboxProviderService


class FakeDocker:
    """Records CLI calls and answers them from a list of (predicate, result)."""

    def __init__(self, rules=None):
        self.calls: list[dict] = []
        self.rules = list(rules or [])

    async def __call__(self, *args, input=None, timeout=120):
        self.calls.append({"args": args, "input": input})
        for matches, result in self.rules:
            if matches(args):
                return result(args) if callable(result) else result
        return CommandResult(0, "", "")

    def commands(self) -> list[tuple]:
        return [call["args"] for call in self.calls]

    def find(self, first: str) -> list[tuple]:
        return [args for args in self.commands() if args and args[0] == first]


@pytest.fixture
def fake_docker(monkeypatch):
    fake = FakeDocker()

    async def install(rules):
        fake.rules = list(rules)
        monkeypatch.setattr(docker_module, "_docker", fake)
        return fake

    fake.install = install
    return fake


def ok(stdout: str = "") -> CommandResult:
    return CommandResult(0, stdout, "")


def payload(matched, out):
    """A rule that answers a call whose leading arguments are ``matched``."""
    return (lambda args: args[:len(matched)] == matched, ok(out))


def host_run(monkeypatch):
    monkeypatch.setattr(docker_module, "_in_container", lambda: False)


def container_run(monkeypatch):
    monkeypatch.setattr(docker_module, "_in_container", lambda: True)


def test_docker_needs_no_key_and_the_catalog_says_so(store, config):
    spec = kind_spec("docker")
    assert spec.required == ()
    assert spec.verified and not spec.customizable
    # A local container resizes per create and is paused instead of killed.
    assert {"pause", "sizing", "templates", "shell_sudo"} <= spec.capabilities
    # Only the agent port is reachable, so the portal proxy must know.
    assert "ports" not in spec.capabilities

    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "local", "kind": "docker", "settings": {"default": "1"}})
    assert created["kind"] == "docker" and created["is_default"] is True
    # Without a key the reconciler still has to maintain these sandboxes.
    assert svc.available() is True
    assert [p.kind for p in svc.enumerable_providers()] == ["docker"]


async def test_host_run_publishes_the_agent_port_and_uses_the_host_gateway(
        monkeypatch, fake_docker, config):
    host_run(monkeypatch)
    fake = await fake_docker.install([
        (lambda args: args[0] == "port", ok("127.0.0.1:32768\n")),
    ])
    provider = DockerSandboxProvider({}, instance_id="inst-a")
    handle = await provider.create(envs={"ANKA_API_KEY": "k", "ANKACLOUD_THREAD_ID": "t-1"},
                                   timeout=600, vcpu=2, ram_mb=2048)

    create = fake.find("create")[0]
    assert "--network" in create and create[create.index("--network") + 1] == "bridge"
    assert "-p" in create and create[create.index("-p") + 1] == "127.0.0.1::8080"
    assert create[create.index("--memory") + 1] == "2048m"
    assert create[create.index("--cpus") + 1] == "2"
    assert "ANKA_API_KEY=k" in create and "HOME=/home/user" in create
    assert create[-3:] == (kind_spec("docker").default_template, "sleep", "infinity")
    assert "ankacloud.sandbox.thread=t-1" in create
    assert "ankacloud.sandbox.instance=inst-a" in create
    # The control plane is on the host, so the sandbox names it through the
    # daemon's gateway — the same URL the memory config uses.
    assert handle.agent_url == "http://127.0.0.1:32768"
    assert handle.control_plane_url(8000) == "http://host.docker.internal:8000"
    assert handle.template == kind_spec("docker").default_template
    assert handle.used_bootstrap is False


async def test_in_a_container_both_sides_use_the_shared_network(monkeypatch, fake_docker):
    container_run(monkeypatch)
    net_template = "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}"

    fake = await fake_docker.install([
        (lambda args: args[:3] == ("inspect", "--format", "{{.Id}}"), ok("cp-id")),
        (lambda args: args[:3] == ("inspect", "--format", net_template), ok("repo_default ")),
        (lambda args: args[0] == "inspect" and "index .NetworkSettings.Networks" in args[2],
         ok("172.18.0.2")),
        (lambda args: args[0] == "inspect" and args[2].startswith("{{range .NetworkSettings.Networks}}"),
         ok("172.18.0.3 ")),
    ])
    handle = await DockerSandboxProvider({}).create(envs={}, timeout=600)

    create = fake.find("create")[0]
    assert create[create.index("--network") + 1] == "repo_default"
    assert "-p" not in create  # nothing is published to the host
    assert handle.agent_url == "http://172.18.0.3:8080"
    assert handle.control_plane_url(8000) == "http://172.18.0.2:8000"


async def test_an_explicit_network_setting_wins(monkeypatch, fake_docker):
    host_run(monkeypatch)
    fake = await fake_docker.install([(lambda args: args[0] == "port", ok("127.0.0.1:32000"))])
    await DockerSandboxProvider({"network": "anka-net"}).create(envs={}, timeout=600)
    create = fake.find("create")[0]
    assert create[create.index("--network") + 1] == "anka-net"


async def test_connect_resumes_a_paused_container_and_reuses_its_network(monkeypatch, fake_docker):
    container_run(monkeypatch)
    net_template = "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}"
    fake = await fake_docker.install([
        (lambda args: args[0] == "inspect" and args[2] == "{{.State.Status}}", ok("paused")),
        (lambda args: args[0] == "inspect" and args[2] == "{{.Config.Image}}", ok("img:1")),
        (lambda args: args[0] == "inspect" and args[2] == net_template, ok("repo_default ")),
        (lambda args: args[0] == "inspect" and "index .NetworkSettings.Networks" in args[2],
         ok("172.18.0.2")),
        (lambda args: args[0] == "inspect" and args[2].startswith("{{range .NetworkSettings.Networks}}"),
         ok("172.18.0.9 ")),
    ])
    handle = await DockerSandboxProvider({}).connect("ankacloud-abcd1234", timeout=60)

    assert ["unpause", "ankacloud-abcd1234"] in [list(c) for c in fake.commands()]
    assert handle.sandbox_id == "ankacloud-abcd1234"
    assert handle.template == "img:1"
    assert handle.agent_url == "http://172.18.0.9:8080"


async def test_run_streams_env_and_cwd_through_exec(fake_docker):
    fake = await fake_docker.install([])
    handle = docker_module.DockerSandbox("ankacloud-x", image="img", agent_url="http://127.0.0.1:1",
                                         control_plane_host="host.docker.internal")
    await handle.run("ls", cwd="/home/user/workspace/repo", envs={"A": "1"}, timeout=30)
    assert fake.commands()[-1] == (
        "exec", "-w", "/home/user/workspace/repo", "-e", "A=1",
        "ankacloud-x", "sh", "-lc", "ls",
    )


async def test_files_write_mkdirs_and_streams_the_bytes(fake_docker):
    fake = await fake_docker.install([])
    handle = docker_module.DockerSandbox("ankacloud-x", image="img", agent_url="http://127.0.0.1:1",
                                         control_plane_host="host.docker.internal")
    await handle.files_write("/home/user/.config/ankaloop/config.toml", "key = 1")
    call = fake.calls[-1]
    assert call["args"][-3] == "sh" and "mkdir -p /home/user/.config/ankaloop" in call["args"][-1]
    assert call["input"] == b"key = 1"


async def test_wait_ready_starts_the_runtime_when_nothing_answers(monkeypatch, fake_docker):
    class Dead:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(docker_module.httpx, "AsyncClient", Dead)
    fake = await fake_docker.install([
        (lambda args: args[0] == "exec" and args[-1].startswith("kill -0"), CommandResult(1, "", "")),
    ])
    handle = docker_module.DockerSandbox("ankacloud-x", image="img", agent_url="http://127.0.0.1:1",
                                         control_plane_host="host.docker.internal")
    await handle._ensure_runtime()
    args = fake.commands()
    assert any(a[0] == "exec" and a[1] == "-i" for a in args)  # the script was written
    assert any(a[0] == "exec" and a[1] == "-d" for a in args)  # ... and started detached
    # A second call would see the pid alive and start nothing.
    fake.rules = [(lambda a: a[0] == "exec" and a[-1].startswith("kill -0"), ok())]
    before = len(fake.calls)
    await handle._ensure_runtime()
    assert [c["args"][0] for c in fake.calls[before:]] == ["exec"]


async def test_kill_id_treats_a_missing_container_as_gone(fake_docker):
    await fake_docker.install([
        (lambda args: args[0] == "rm", CommandResult(1, "", "Error: No such container: gone")),
    ])
    assert await DockerSandboxProvider({}).kill_id("gone") is True


async def test_the_orphan_sweep_only_lists_old_unreferenced_sandboxes(fake_docker):
    listed = ("ankacloud-old\t2026-01-01 00:00:00 +0000 UTC\n"
              "ankacloud-new\t2099-01-01 00:00:00 +0000 UTC\n"
              "ankacloud-live\t2026-01-01 00:00:00 +0000 UTC\n")
    fake = await fake_docker.install([(lambda args: args[0] == "ps", ok(listed))])
    provider = DockerSandboxProvider({}, instance_id="inst-a")
    orphans = await provider.list_unreferenced({"ankacloud-live"}, min_age=60)
    assert orphans == ["ankacloud-old"]
    # Both the sandbox marker and this instance's label gate the listing, so
    # legacy containers and another control plane's containers never match.
    ps = fake.find("ps")[0]
    assert "label=ankacloud.sandbox=1" in ps
    assert "label=ankacloud.sandbox.instance=inst-a" in ps


async def test_the_orphan_sweep_skips_without_an_instance_id(fake_docker):
    fake = await fake_docker.install([])
    provider = DockerSandboxProvider({})
    assert await provider.list_unreferenced({"ankacloud-live"}, min_age=60) == []
    assert fake.find("ps") == []


async def test_ping_reports_the_daemon_and_its_containers(fake_docker):
    await fake_docker.install([
        (lambda args: args[0] == "info", ok("29.10.2\n")),
        (lambda args: args[0] == "ps", ok("a\nb\n")),
    ])
    assert await DockerSandboxProvider({}).ping() == "Docker 29.10.2 — 2 sandbox container(s)"


async def test_expose_only_knows_the_agent_port(fake_docker):
    handle = docker_module.DockerSandbox("ankacloud-x", image="img",
                                         agent_url="http://127.0.0.1:32768",
                                         control_plane_host="host.docker.internal")
    assert await handle.expose(8080) == "http://127.0.0.1:32768"
    with pytest.raises(Unsupported):
        await handle.expose(3000)
    # There is no public per-port URL to promise before an exposure.
    assert handle.url_for(3000) is None


async def test_memory_reaches_a_docker_control_plane_without_any_public_url(config):
    """The whole point of the local runtime: no tunnel, no E2B key."""
    handle = docker_module.DockerSandbox("ankacloud-x", image="img",
                                         agent_url="http://127.0.0.1:32768",
                                         control_plane_host="host.docker.internal")
    config._memory_public_url = ""
    config.public_url = ""
    config.memory_token = "mem-tok"
    toml = config.render_sandbox_config_toml("t-1234abcd", memory_base_url=config.memory_url(handle))
    assert 'url = "http://host.docker.internal:8000/api/memory/threads/t-1234abcd"' in toml
