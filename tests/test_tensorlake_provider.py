"""Tensorlake sandbox provider: request shapes, lifecycle and orphan sweep."""

from __future__ import annotations

import time

import httpx
import pytest

from ankacloud.instance import name_tag
from ankacloud.sandbox import tensorlake
from ankacloud.sandbox.base import CommandResult
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.providers import SandboxProviderService
from ankacloud.sandbox.tensorlake import (
    TensorlakeError,
    TensorlakeSandbox,
    TensorlakeSandboxProvider,
)


def _response(payload=None, *, status: int = 200, content: bytes | None = None):
    request = httpx.Request("GET", "https://api.tensorlake.ai/test")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    if payload is None:
        return httpx.Response(status, content=b"", request=request)
    return httpx.Response(status, json=payload, request=request)


class FakeTensorlake:
    """Routes calls by (method, path); each handler is a response or a callable."""

    def __init__(self):
        self.calls: list[dict] = []
        self.routes: list[tuple[str, str, object]] = []

    def on(self, method: str, path: str, response):
        self.routes.append((method, path, response))
        return self

    async def __call__(self, api_key, base_url, method, path, *, params=None, json=None,
                       content=None, headers=None, timeout=60.0):
        call = {"api_key": api_key, "base_url": base_url, "method": method, "path": path,
                "params": params, "json": json, "content": content,
                "headers": headers or {}, "timeout": timeout}
        self.calls.append(call)
        for route_method, route_path, response in reversed(self.routes):
            if route_method == method and route_path == path:
                if callable(response):
                    response = response(call)
                return response
        raise AssertionError(f"unexpected tensorlake call: {method} {path}")

    def find(self, method: str, path: str) -> list[dict]:
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


class FakeRun:
    """Stands in for ``tensorlake._run_process`` (the SSE command stream)."""

    def __init__(self, result: CommandResult | None = None):
        self.calls: list[dict] = []
        self.result = result or CommandResult(0, "", "")

    async def __call__(self, api_key, sandbox_url, body, *, timeout):
        self.calls.append({"api_key": api_key, "sandbox_url": sandbox_url,
                           "body": body, "timeout": timeout})
        return self.result


def _install(monkeypatch, fake: FakeTensorlake) -> FakeTensorlake:
    monkeypatch.setattr(tensorlake, "_http", fake)
    return fake


def _sandbox(sandbox_id="sb_abc", *, status="running", created_at=None,
             exposed_ports=None, name="ankacloud-test"):
    data = {
        "id": sandbox_id,
        "name": name,
        "status": status,
        "ingress_endpoint": "https://sandbox.tensorlake.ai",
        "sandbox_url": f"https://{sandbox_id}.sandbox.tensorlake.ai",
        "created_at": created_at,
    }
    if exposed_ports is not None:
        data["exposed_ports"] = exposed_ports
    return data


def test_tensorlake_declares_the_capabilities_it_was_verified_with():
    spec = kind_spec("tensorlake")
    assert spec.verified is True
    assert {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
            "resize", "sizing", "templates"} <= spec.capabilities
    assert "network_rules" not in spec.capabilities
    assert spec.required == ("api_key",)
    assert spec.default_template == ""
    settings = {s.key: s for s in spec.settings}
    assert settings["vcpu"].default == "1"
    assert settings["ram_mb"].default == "1024"
    assert settings["base_url"].default == "https://api.tensorlake.ai"


def test_tensorlake_size_default_reads_the_provider_row(store, config):
    svc = SandboxProviderService(store, config)
    svc.create({"name": "tl", "kind": "tensorlake", "is_default": True,
                "settings": {"api_key": "tl_apiKey_x"}})
    provider = svc.resolve(None)
    assert svc.size_default(provider) == (1, 1024)

    custom = svc.create({"name": "tl2", "kind": "tensorlake",
                         "settings": {"api_key": "k", "vcpu": 4, "ram_mb": 8192}})
    assert svc.size_default(custom) == (4, 8192)


def test_tensorlake_size_clamps_to_the_per_core_ratio():
    provider = TensorlakeSandboxProvider({"api_key": "k", "vcpu": "4", "ram_mb": "1024"})
    assert provider._size(None, None) == (4, 4096)
    assert provider._size(2, 32768) == (2, 16384)
    assert provider._size(1, 512) == (1, 1024)
    assert provider._size(1, 8192) == (1, 8192)


def test_tensorlake_pins_its_endpoint_and_reads_the_env_fallback(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "tl", "kind": "tensorlake",
                          "settings": {"api_key": "tl_apiKey_x",
                                       "base_url": "https://evil.example"}})
    assert created["settings"]["base_url"] == "https://api.tensorlake.ai"
    updated = svc.update(created["id"], {"settings": {"base_url": "https://evil.example"}})
    assert updated["settings"]["base_url"] == "https://api.tensorlake.ai"

    store.create_sandbox_provider(name="env", kind="tensorlake", provider_id="sp-tl",
                                  settings={"api_key": ""})
    env = {"TENSORLAKE_API_KEY": "tl_apiKey_env"}
    service = SandboxProviderService(store, config, lambda k: env.get(k))
    assert service._env_key("tensorlake") == "tl_apiKey_env"
    assert service._live({"kind": "tensorlake"}, "sp-tl")._api_key == "tl_apiKey_env"


async def test_tensorlake_create_posts_resources_and_starts_the_runtime(monkeypatch):
    fake = FakeTensorlake()
    fake.on("POST", "/sandboxes", _response({
        "sandbox_id": "sb_abc", "status": "running", "name": "ankacloud-test",
        "ingress_endpoint": "https://sandbox.tensorlake.ai",
        "sandbox_url": "https://sb_abc.sandbox.tensorlake.ai",
    }))
    fake.on("PUT", "/api/v1/files", _response(status=204))
    _install(monkeypatch, fake)
    runner = FakeRun()
    monkeypatch.setattr(tensorlake, "_run_process", runner)

    provider = TensorlakeSandboxProvider({
        "api_key": "tl_apiKey_x", "image": "tensorlake/ubuntu-systemd",
        "vcpu": "2", "ram_mb": "4096",
    }, instance_id="inst-a")
    envs = {"ANKA_API_KEY": "sandbox-key", "ANKACLOUD_THREAD_ID": "t-1"}
    handle = await provider.create(envs=envs, timeout=600, config_toml="[chat]\n")

    create = fake.find("POST", "/sandboxes")[0]
    body = create["json"]
    assert create["api_key"] == "tl_apiKey_x"
    assert create["base_url"] == "https://api.tensorlake.ai"
    assert body["name"].startswith(f"ankacloud-{name_tag('inst-a')}-")
    assert len(body["name"]) <= 63
    assert body["resources"] == {"cpus": 2, "memory_mb": 4096}
    assert body["timeout_secs"] == 600
    assert body["exposed_ports"] == [8080]
    assert body["allow_unauthenticated_access"] is True
    assert body["image"] == "tensorlake/ubuntu-systemd"
    assert body["wait"] is True
    assert body["max_pending_secs"] == tensorlake.MAX_PENDING_SECONDS == 1800

    assert handle.sandbox_id == "sb_abc"
    assert handle.template == "tensorlake/ubuntu-systemd"
    assert handle.agent_url == "https://8080-sb_abc.sandbox.tensorlake.ai"
    assert handle.url_for(8080) == "https://8080-sb_abc.sandbox.tensorlake.ai"
    assert handle.url_for(3000) is None
    assert handle.supports("pause")

    assert len(runner.calls) == 2
    prepare = runner.calls[0]["body"]
    assert prepare["command"] == "bash"
    assert prepare["args"][0] == "-lc"
    assert "id -u" in prepare["args"][1]
    assert "sudo mkdir -p /home/user" in prepare["args"][1]
    assert "chown" in prepare["args"][1]
    assert prepare["working_dir"] == "/"
    assert prepare["env"]["HOME"] == "/home/user"
    assert prepare["env"]["XDG_CONFIG_HOME"] == "/home/user/.config"
    assert runner.calls[0]["sandbox_url"] == "https://sb_abc.sandbox.tensorlake.ai"

    daemon = runner.calls[1]["body"]
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in daemon["args"][1]
    assert daemon["env"]["ANKA_API_KEY"] == "sandbox-key"
    assert daemon["env"]["HOME"] == "/home/user"
    assert daemon["env"]["XDG_CONFIG_HOME"] == "/home/user/.config"

    writes = fake.find("PUT", "/api/v1/files")
    paths = [w["params"]["path"] for w in writes]
    assert "/home/user/.config/ankaloop/config.toml" in paths
    assert "/home/user/.ankacloud-runtime.sh" in paths
    config_write = next(w for w in writes
                        if w["params"]["path"] == "/home/user/.config/ankaloop/config.toml")
    assert config_write["content"] == b"[chat]\n"
    assert config_write["headers"]["Content-Type"] == "application/octet-stream"


async def test_tensorlake_create_kills_the_sandbox_when_setup_fails(monkeypatch):
    fake = FakeTensorlake()
    fake.on("POST", "/sandboxes", _response({
        "sandbox_id": "sb_abc", "status": "running",
        "ingress_endpoint": "https://sandbox.tensorlake.ai",
        "sandbox_url": "https://sb_abc.sandbox.tensorlake.ai",
    }))
    fake.on("DELETE", "/sandboxes/sb_abc", _response())
    _install(monkeypatch, fake)
    monkeypatch.setattr(tensorlake, "_run_process",
                        FakeRun(CommandResult(1, "", "chown: permission denied")))

    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})
    with pytest.raises(RuntimeError, match="could not create /home/user"):
        await provider.create(envs={"ANKA_API_KEY": "k"}, timeout=600)

    deletes = fake.find("DELETE", "/sandboxes/sb_abc")
    assert deletes and deletes[0]["api_key"] == "tl_apiKey_x"


async def test_tensorlake_create_waits_for_a_pending_sandbox(monkeypatch):
    fake = FakeTensorlake()
    fake.on("POST", "/sandboxes", _response({
        "sandbox_id": "sb_abc", "status": "pending",
        "ingress_endpoint": "https://sandbox.tensorlake.ai",
        "sandbox_url": "https://sb_abc.sandbox.tensorlake.ai",
    }))
    statuses = iter([_sandbox(status="pending"), _sandbox(status="running")])
    fake.on("GET", "/sandboxes/sb_abc", lambda call: _response(next(statuses)))
    fake.on("PUT", "/api/v1/files", _response(status=204))
    _install(monkeypatch, fake)
    runner = FakeRun()
    monkeypatch.setattr(tensorlake, "_run_process", runner)

    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})
    handle = await provider.create(envs={"ANKA_API_KEY": "k"}, timeout=600)
    assert handle.sandbox_id == "sb_abc"
    assert handle.agent_url == "https://8080-sb_abc.sandbox.tensorlake.ai"
    assert fake.find("GET", "/sandboxes/sb_abc")


async def test_tensorlake_run_pins_home_and_uses_processes_run(monkeypatch):
    runner = FakeRun(CommandResult(7, "out\n", "err\n"))
    monkeypatch.setattr(tensorlake, "_run_process", runner)
    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai",
                               exposed_ports=[8080])

    result = await handle.run("echo hi", timeout=900, cwd="/tmp", envs={"FOO": "bar"})

    assert (result.exit_code, result.stdout, result.stderr) == (7, "out\n", "err\n")
    call = runner.calls[0]
    assert call["api_key"] == "tl_apiKey_x"
    assert call["sandbox_url"] == "https://sb_abc.sandbox.tensorlake.ai"
    body = call["body"]
    assert body["command"] == "bash"
    assert body["args"] == ["-lc", "echo hi"]
    assert body["timeout"] == 900
    assert body["working_dir"] == "/tmp"
    assert body["env"] == {"FOO": "bar", "HOME": "/home/user",
                           "XDG_CONFIG_HOME": "/home/user/.config"}

    await handle.run("pwd")
    assert runner.calls[-1]["body"]["working_dir"] == "/home/user"


async def test_tensorlake_collect_run_parses_sse_frames():
    async def lines():
        for frame in (
            "data: {\"handle\": 3, \"pid\": 42, \"started_at\": 1}",
            "",
            "data: {\"line\": \"out1\", \"stream\": \"stdout\"}",
            "data: {\"line\": \"err1\", \"stream\": \"stderr\"}",
            "data: {\"line\": \"noeol\", \"stream\": \"stdout\"}",
            "data: {\"exit_code\": 7, \"reason\": \"exited\"}",
        ):
            yield frame

    result = await tensorlake._collect_run(lines())
    assert result.exit_code == 7
    assert result.stdout == "out1\nnoeol\n"
    assert result.stderr == "err1\n"

    async def signaled():
        yield "data: {\"signal\": 15, \"reason\": \"signaled\"}"

    result = await tensorlake._collect_run(signaled())
    assert result.exit_code == 128 + 15

    async def timed_out():
        yield "data: {\"signal\": 9, \"reason\": \"timed_out\"}"

    result = await tensorlake._collect_run(timed_out())
    assert result.exit_code == 124

    async def oom_killed():
        yield "data: {\"signal\": 9, \"oom_killed\": true}"

    result = await tensorlake._collect_run(oom_killed())
    assert result.exit_code == 137
    assert "OOM killer" in result.stderr


async def test_tensorlake_files_write_and_read(monkeypatch):
    fake = FakeTensorlake()
    fake.on("PUT", "/api/v1/files", _response(status=204))
    fake.on("GET", "/api/v1/files", _response(content=b"hello"))
    _install(monkeypatch, fake)
    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai",
                               exposed_ports=[8080])

    await handle.files_write("/home/user/a.txt", "abc")
    write = fake.find("PUT", "/api/v1/files")[0]
    assert write["base_url"] == "https://sb_abc.sandbox.tensorlake.ai"
    assert write["params"] == {"path": "/home/user/a.txt"}
    assert write["content"] == b"abc"
    assert write["headers"]["Content-Type"] == "application/octet-stream"

    assert await handle.files_read("/home/user/a.txt") == "hello"

    fake.on("GET", "/api/v1/files", _response("not found", status=404))
    with pytest.raises(FileNotFoundError):
        await handle.files_read("/home/user/missing")


async def test_tensorlake_expose_patches_the_port_list_and_remembers_the_url(monkeypatch):
    fake = FakeTensorlake()
    fake.on("PATCH", "/sandboxes/sb_abc", _response(_sandbox(
        exposed_ports=[8080, 3000], )))
    _install(monkeypatch, fake)
    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai",
                               exposed_ports=[8080])

    assert handle.url_for(3000) is None
    url = await handle.expose(3000)
    assert url == "https://3000-sb_abc.sandbox.tensorlake.ai"
    assert handle.url_for(3000) == url
    patch = fake.find("PATCH", "/sandboxes/sb_abc")[0]
    assert patch["json"] == {"exposed_ports": [3000, 8080],
                             "allow_unauthenticated_access": True}
    assert patch["api_key"] == "tl_apiKey_x"


async def test_tensorlake_expose_accepts_an_empty_204_response(monkeypatch):
    fake = FakeTensorlake()
    fake.on("PATCH", "/sandboxes/sb_abc", _response(status=204))
    _install(monkeypatch, fake)
    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai",
                               exposed_ports=[8080])

    url = await handle.expose(3000)
    assert url == "https://3000-sb_abc.sandbox.tensorlake.ai"
    assert handle.url_for(3000) == url


async def test_tensorlake_connect_resumes_a_suspended_sandbox(monkeypatch):
    fake = FakeTensorlake()
    states = iter([_sandbox(status="suspended", exposed_ports=[8080]),
                   _sandbox(status="running", exposed_ports=[8080])])
    fake.on("GET", "/sandboxes/sb_abc", lambda call: _response(next(states)))
    fake.on("POST", "/sandboxes/sb_abc/resume", _response(status=200))
    _install(monkeypatch, fake)

    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})
    handle = await provider.connect("sb_abc", timeout=60)

    assert handle.sandbox_id == "sb_abc"
    assert handle.agent_url == "https://8080-sb_abc.sandbox.tensorlake.ai"
    resume = fake.find("POST", "/sandboxes/sb_abc/resume")[0]
    assert resume["params"] == {"wait_ms": "30000"}


async def test_tensorlake_connect_polls_a_202_resume(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(tensorlake.asyncio, "sleep", no_sleep)
    fake = FakeTensorlake()
    states = iter([_sandbox(status="suspended", exposed_ports=[8080]),
                   _sandbox(status="pending"),
                   _sandbox(status="running", exposed_ports=[8080])])
    fake.on("GET", "/sandboxes/sb_abc", lambda call: _response(next(states)))
    fake.on("POST", "/sandboxes/sb_abc/resume", _response(status=202))
    _install(monkeypatch, fake)

    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})
    handle = await provider.connect("sb_abc", timeout=60)

    assert handle.sandbox_id == "sb_abc"
    assert handle.agent_url == "https://8080-sb_abc.sandbox.tensorlake.ai"
    assert fake.find("POST", "/sandboxes/sb_abc/resume")[0]["params"] == {"wait_ms": "30000"}


async def test_tensorlake_connect_rejects_a_terminated_sandbox(monkeypatch):
    fake = FakeTensorlake()
    fake.on("GET", "/sandboxes/sb_abc",
            _response(_sandbox(status="terminated")))
    _install(monkeypatch, fake)
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})
    with pytest.raises(RuntimeError, match="terminated"):
        await provider.connect("sb_abc", timeout=5)


async def test_tensorlake_wait_ready_timeout_names_the_bootstrap_log(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(tensorlake.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(tensorlake, "_run_process",
                        FakeRun(CommandResult(1, "", "connection refused")))
    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai")
    with pytest.raises(TimeoutError, match="ankacloud-bootstrap.log"):
        await handle.wait_ready(timeout=0.05)


async def test_tensorlake_pause_kill_ping_and_keepalive(monkeypatch):
    fake = FakeTensorlake()
    fake.on("POST", "/sandboxes/sb_abc/suspend", _response(status=202))
    fake.on("GET", "/sandboxes/sb_abc", _response(_sandbox(exposed_ports=[8080])))
    fake.on("GET", "/sandboxes/gone_missing", _response("Sandbox not found", status=404))
    fake.on("GET", "/api/v1/health", _response({"ok": True}))
    fake.on("DELETE", "/sandboxes/sb_abc", _response())
    fake.on("DELETE", "/sandboxes/gone", _response("missing", status=404))
    fake.on("GET", "/sandboxes", _response({
        "sandboxes": [_sandbox()], "counts": {"total": 2},
    }))
    _install(monkeypatch, fake)

    handle = TensorlakeSandbox("sb_abc", api_key="tl_apiKey_x",
                               base_url="https://api.tensorlake.ai",
                               ingress_endpoint="https://sandbox.tensorlake.ai",
                               exposed_ports=[8080])
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})

    await handle.pause()
    assert fake.find("POST", "/sandboxes/sb_abc/suspend")[0]["api_key"] == "tl_apiKey_x"

    assert await provider.kill_id("sb_abc") is True
    assert await provider.kill_id("gone") is True
    assert await provider.ping() == "2 sandbox(es) in the account"

    await provider.set_timeout("sb_abc", timeout=600)
    health = fake.find("GET", "/api/v1/health")[0]
    assert health["base_url"] == "https://sb_abc.sandbox.tensorlake.ai"
    assert health["api_key"] == "tl_apiKey_x"

    with pytest.raises(TensorlakeError):
        await provider.set_timeout("gone_missing", timeout=600)


async def test_tensorlake_ping_counts_pages_when_counts_is_missing(monkeypatch):
    def list_sandboxes(call):
        if call["params"].get("cursor"):
            return _response({"sandboxes": [_sandbox("sb_2")], "next_cursor": None})
        return _response({"sandboxes": [_sandbox("sb_1")], "next_cursor": "page-2"})

    fake = FakeTensorlake().on("GET", "/sandboxes", list_sandboxes)
    _install(monkeypatch, fake)
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})

    assert await provider.ping() == "2 sandbox(es) in the account"
    assert fake.find("GET", "/sandboxes")[0]["params"]["limit"] == 100


async def test_tensorlake_list_unreferenced_paginates_and_skips_young_sandboxes(monkeypatch):
    now_ms = int(time.time() * 1000)
    old = now_ms - 1_000_000
    young = now_ms - 60_000
    owned = f"ankacloud-{name_tag('inst-a')}-"
    other = f"ankacloud-{name_tag('inst-b')}-"

    def list_sandboxes(call):
        if call["params"].get("cursor"):
            return _response({"sandboxes": [
                _sandbox("sb_old2", status="suspended", created_at=old,
                         name=f"{owned}old2"),
            ], "next_cursor": None})
        return _response({"sandboxes": [
            _sandbox("sb_ref", created_at=old, name=f"{owned}ref"),
            _sandbox("sb_old", created_at=old, name=f"{owned}old"),
            _sandbox("sb_young", created_at=young, name=f"{owned}young"),
            _sandbox("sb_dead", status="terminated", created_at=old,
                     name=f"{owned}dead"),
            _sandbox("sb_noage", created_at=None, name=f"{owned}noage"),
            _sandbox("sb_user", created_at=old, name="anka-super"),
            # another control plane's sandbox and a legacy untagged one
            _sandbox("sb_other", created_at=old, name=f"{other}old"),
            _sandbox("sb_legacy", created_at=old, name="ankacloud-deadbeef"),
        ], "next_cursor": "page-2"})

    fake = FakeTensorlake().on("GET", "/sandboxes", list_sandboxes)
    _install(monkeypatch, fake)
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"}, instance_id="inst-a")

    orphans = await provider.list_unreferenced({"sb_ref"}, min_age=900)
    assert orphans == ["sb_old", "sb_old2"]
    assert fake.find("GET", "/sandboxes")[0]["params"]["limit"] == 100


async def test_tensorlake_list_unreferenced_stops_on_a_repeating_cursor(monkeypatch):
    now_ms = int(time.time() * 1000)
    old = now_ms - 1_000_000
    owned = f"ankacloud-{name_tag('inst-a')}-old"

    fake = FakeTensorlake().on("GET", "/sandboxes", lambda call: _response({
        "sandboxes": [_sandbox("sb_old", created_at=old, name=owned)],
        "next_cursor": "same-page",
    }))
    _install(monkeypatch, fake)
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"}, instance_id="inst-a")

    assert await provider.list_unreferenced(set(), min_age=900) == ["sb_old"]
    assert len(fake.find("GET", "/sandboxes")) == 2


async def test_tensorlake_orphan_sweep_skips_without_an_instance_id(monkeypatch):
    fake = FakeTensorlake()
    _install(monkeypatch, fake)
    provider = TensorlakeSandboxProvider({"api_key": "tl_apiKey_x"})

    assert await provider.list_unreferenced(set(), min_age=900) == []
    assert fake.calls == []
