"""Sandcovery sandbox provider: request shapes, lifecycle and orphan sweep."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from ankacloud.sandbox import sandcovery
from ankacloud.sandbox.base import Unsupported
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.providers import SandboxProviderService
from ankacloud.sandbox.sandcovery import SandcoverySandbox, SandcoverySandboxProvider


def _response(payload=None, *, status: int = 200, content: bytes | None = None):
    request = httpx.Request("GET", "https://www.sandcovery.com/test")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    if payload is None:
        return httpx.Response(status, content=b"", request=request)
    return httpx.Response(status, json=payload, request=request)


class FakeSandcovery:
    """Routes calls by (method, path); each handler is a payload or a callable."""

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
        raise AssertionError(f"unexpected sandcovery call: {method} {path}")

    def find(self, method: str, path: str) -> list[dict]:
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


def _install(monkeypatch, fake: FakeSandcovery) -> FakeSandcovery:
    monkeypatch.setattr(sandcovery, "_http", fake)
    return fake


def _sandbox(sandbox_id="sbx_abc", *, status="running", created_at=None,
             name="ankacloud-test", ttl_seconds=600, expires_at=None, image=None):
    return {
        "id": sandbox_id,
        "name": name,
        "status": status,
        "slug": "runcloud/2x4",
        "provider": "runcloud",
        "vcpu": 2,
        "memory_mib": 4096,
        "ttl_seconds": ttl_seconds,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "expires_at": expires_at or (
            datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(),
        "image": image,
    }


def _preview(port=8080, token="sandcovery-machine-tok"):
    return _response({
        "port": port,
        "url": f"https://abc-{port}.sandcovery.app/?sandcovery-preview=signed",
        "machine_token": token,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "headers": {},
    })


def test_sandcovery_declares_the_capabilities_it_was_verified_with():
    spec = kind_spec("sandcovery")
    assert spec.verified is True
    assert {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
            "resize", "templates"} <= spec.capabilities
    # The slug picks the size, and GitHub secrets travel as env vars.
    assert "sizing" not in spec.capabilities
    assert "network_rules" not in spec.capabilities
    assert spec.required == ("api_key",)
    settings = {s.key: s for s in spec.settings}
    assert settings["base_url"].default == "https://www.sandcovery.com"
    assert settings["slug"].default == "sandcovery/2x4"


def test_sandcovery_pins_its_endpoint_and_reads_the_env_fallback(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "sd", "kind": "sandcovery",
                          "settings": {"api_key": "ak_x", "base_url": "https://evil.example"}})
    assert created["settings"]["base_url"] == "https://www.sandcovery.com"
    assert created["settings"]["slug"] == "sandcovery/2x4"
    updated = svc.update(created["id"],
                         {"settings": {"base_url": "https://evil.example"}})
    assert updated["settings"]["base_url"] == "https://www.sandcovery.com"

    store.create_sandbox_provider(name="env", kind="sandcovery", provider_id="sp-sd",
                                  settings={"api_key": ""})
    env = {"SANDCOVERY_API_KEY": "ak_env"}
    service = SandboxProviderService(store, config, lambda k: env.get(k))
    assert service._env_key("sandcovery") == "ak_env"
    assert service._live({"kind": "sandcovery"}, "sp-sd")._api_key == "ak_env"


async def test_sandcovery_create_posts_slug_env_and_starts_the_runtime(monkeypatch):
    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes", _response(_sandbox("sbx_abc"), status=201))
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", _response({
        "stdout": "", "stderr": "", "exit_code": 0, "duration_ms": 1, "timed_out": False,
    }))
    fake.on("PUT", "/api/v1/sandboxes/sbx_abc/files/content", _response({
        "name": "file", "path": "/home/user/file", "size_bytes": 1,
        "type": "file", "modified_at": None,
    }))
    _install(monkeypatch, fake)

    provider = SandcoverySandboxProvider({
        "api_key": "ak_x", "slug": "sandcovery/2x4:fastest", "image": "python:3.12",
    })
    envs = {"ANKA_API_KEY": "sandbox-key", "ANKACLOUD_THREAD_ID": "t-1"}
    handle = await provider.create(envs=envs, timeout=600, config_toml="[chat]\n")

    create = fake.find("POST", "/api/v1/sandboxes")[0]
    body = create["json"]
    assert create["headers"]["Idempotency-Key"]
    assert create["api_key"] == "ak_x"
    assert body["slug"] == "sandcovery/2x4:fastest"
    assert body["ttl_seconds"] == 600
    assert body["name"].startswith("ankacloud-")
    assert body["ports"] == [8080]
    assert body["env"] == envs
    assert body["image"] == "python:3.12"
    assert "auto_extend" not in body

    assert handle.sandbox_id == "sbx_abc"
    assert handle.template == "python:3.12"

    execs = fake.find("POST", "/api/v1/sandboxes/sbx_abc/exec")
    prep = execs[0]["json"]["command"]
    assert "mkdir -p /home/user" in prep
    assert "chown" in prep and "[ -w /home/user ]" in prep
    assert execs[0]["json"]["cwd"] == "/"
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in execs[-1]["json"]["command"]
    runtime_env = execs[-1]["json"]["env"]
    assert runtime_env["HOME"] == "/home/user"
    assert runtime_env["XDG_CONFIG_HOME"] == "/home/user/.config"
    assert runtime_env["ANKA_API_KEY"] == "sandbox-key"

    writes = fake.find("PUT", "/api/v1/sandboxes/sbx_abc/files/content")
    config_writes = [w for w in writes
                     if w["params"]["path"] == "/home/user/.config/ankaloop/config.toml"]
    assert config_writes and config_writes[0]["content"] == b"[chat]\n"
    assert config_writes[0]["headers"]["Content-Type"] == "application/octet-stream"


def test_sandcovery_bootstrap_handles_images_without_git_or_curl():
    script = sandcovery.RUNTIME_SCRIPT
    assert "command -v git" in script and "command -v curl" in script
    assert "apt-get install" in script
    assert "urllib.request" in script


async def test_sandcovery_create_kills_the_sandbox_when_setup_fails(monkeypatch):
    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes", _response(_sandbox("sbx_abc"), status=201))
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", _response({
        "stdout": "", "stderr": "", "exit_code": 0, "duration_ms": 1, "timed_out": False,
    }))
    fake.on("PUT", "/api/v1/sandboxes/sbx_abc/files/content",
            _response({"error": "boom", "message": "boom"}, status=500))
    fake.on("DELETE", "/api/v1/sandboxes/sbx_abc", _response(_sandbox("sbx_abc")))
    _install(monkeypatch, fake)

    provider = SandcoverySandboxProvider({"api_key": "ak_x"})
    with pytest.raises(RuntimeError, match="500"):
        await provider.create(envs={"ANKA_API_KEY": "k"}, timeout=600)

    deletes = fake.find("DELETE", "/api/v1/sandboxes/sbx_abc")
    assert deletes


async def test_sandcovery_run_pins_home_and_reports_timeouts(monkeypatch):
    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", _response({
        "stdout": "out", "stderr": "err", "exit_code": 7, "duration_ms": 1, "timed_out": False,
    }))
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="ak_x",
                               base_url="https://www.sandcovery.com")

    result = await handle.run("echo hi", timeout=90000, cwd="/tmp", envs={"FOO": "bar"})

    assert (result.exit_code, result.stdout, result.stderr) == (7, "out", "err")
    call = fake.find("POST", "/api/v1/sandboxes/sbx_abc/exec")[0]
    body = call["json"]
    assert body["timeout_seconds"] == sandcovery.MAX_EXEC_SECONDS == 86400
    assert body["cwd"] == "/tmp"
    assert body["env"] == {"FOO": "bar", "HOME": "/home/user",
                           "XDG_CONFIG_HOME": "/home/user/.config"}

    await handle.run("pwd")
    assert fake.find("POST", "/api/v1/sandboxes/sbx_abc/exec")[-1]["json"]["cwd"] == "/home/user"

    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", _response({
        "stdout": "", "stderr": "killed", "exit_code": 137, "duration_ms": 1, "timed_out": True,
    }))
    timed_out = await handle.run("sleep 99", timeout=5)
    assert timed_out.exit_code == 124


async def test_sandcovery_retries_exec_with_the_routed_provider_limit(monkeypatch):
    fake = FakeSandcovery()
    calls = {"n": 0}

    def exec_route(call):
        calls["n"] += 1
        if call["json"]["timeout_seconds"] > 600:
            return _response({
                "error": "unsupported",
                "message": "InstaBox runs a command for at most 10m, so set "
                           "timeout_seconds to 600 or less.",
            }, status=422)
        return _response({"stdout": "ok", "stderr": "", "exit_code": 0,
                          "duration_ms": 1, "timed_out": False})

    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", exec_route)
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="k",
                               base_url="https://www.sandcovery.com")

    result = await handle.run("echo hi", timeout=630)
    assert result.ok and result.stdout == "ok"
    timeouts = [c["json"]["timeout_seconds"]
                for c in fake.find("POST", "/api/v1/sandboxes/sbx_abc/exec")]
    assert timeouts == [630, 600]


async def test_sandcovery_files_write_and_read(monkeypatch):
    fake = FakeSandcovery()
    fake.on("PUT", "/api/v1/sandboxes/sbx_abc/files/content", _response({"size": 3}))
    fake.on("GET", "/api/v1/sandboxes/sbx_abc/files/content", _response(content=b"hello"))
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="k",
                               base_url="https://www.sandcovery.com")

    await handle.files_write("/home/user/a.txt", "abc")
    write = fake.find("PUT", "/api/v1/sandboxes/sbx_abc/files/content")[0]
    assert write["params"] == {"path": "/home/user/a.txt"}
    assert write["content"] == b"abc"
    assert write["headers"]["Content-Type"] == "application/octet-stream"
    assert write["api_key"] == "k"

    assert await handle.files_read("/home/user/a.txt") == "hello"

    fake.on("GET", "/api/v1/sandboxes/sbx_abc/files/content",
            _response({"error": "not_found", "message": "missing"}, status=404))
    with pytest.raises(FileNotFoundError):
        await handle.files_read("/home/user/missing")


def test_sandcovery_repeats_the_agent_key_in_x_api_key_header():
    """InstaBox's preview proxy drops Authorization; anka serve takes X-API-Key."""
    from ankacloud.runner import _agent_headers

    handle = SandcoverySandbox("sbx_abc", api_key="k", base_url="https://www.sandcovery.com")
    assert handle.api_key_headers("sand-ankaloop-key") == {"X-API-Key": "sand-ankaloop-key"}
    assert handle.api_key_headers("") == {}
    assert _agent_headers(handle, "sand-ankaloop-key") == {
        "X-API-Key": "sand-ankaloop-key",
        "Authorization": "Bearer sand-ankaloop-key",
    }
    handle._agent_token = "preview-tok"
    assert _agent_headers(handle, "sand-ankaloop-key", authorization=True) == {
        "X-Sandcovery-Preview-Token": "preview-tok",
        "X-API-Key": "sand-ankaloop-key",
        "Authorization": "Bearer sand-ankaloop-key",
    }


async def test_sandcovery_expose_returns_the_origin_and_its_token(monkeypatch):
    fake = FakeSandcovery()
    fake.on("GET", "/api/v1/sandboxes/sbx_abc/ports/8080", _preview(8080))
    fake.on("GET", "/api/v1/sandboxes/sbx_abc/ports/3000", _preview(3000, "tok-3000"))
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="k",
                               base_url="https://www.sandcovery.com")

    assert handle.url_for(8080) == "https://abc-8080.sandcovery.app"
    url = await handle.expose(8080)
    assert url == "https://abc-8080.sandcovery.app"
    assert handle.agent_url == url
    assert handle.traffic_headers == {"X-Sandcovery-Preview-Token": "sandcovery-machine-tok"}
    assert handle.traffic_headers_for(3000) == {}

    other = await handle.expose(3000)
    assert other == "https://abc-3000.sandcovery.app"
    assert handle.traffic_headers_for(3000) == {"X-Sandcovery-Preview-Token": "tok-3000"}


async def test_sandcovery_connect_resumes_a_paused_sandbox(monkeypatch):
    fake = FakeSandcovery()
    states = iter([_sandbox("sbx_abc", status="paused"), _sandbox("sbx_abc", status="running")])
    fake.on("GET", "/api/v1/sandboxes/sbx_abc", lambda call: _response(next(states)))
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/resume", _response(_sandbox("sbx_abc")))
    fake.on("GET", "/api/v1/sandboxes/sbx_abc/ports/8080", _preview(8080))
    _install(monkeypatch, fake)

    provider = SandcoverySandboxProvider({"api_key": "k"})
    handle = await provider.connect("sbx_abc", timeout=60)

    assert handle.sandbox_id == "sbx_abc"
    assert handle.agent_url == "https://abc-8080.sandcovery.app"
    assert handle.traffic_headers == {"X-Sandcovery-Preview-Token": "sandcovery-machine-tok"}
    assert fake.find("POST", "/api/v1/sandboxes/sbx_abc/resume")

    failed = FakeSandcovery().on(
        "GET", "/api/v1/sandboxes/sbx_bad",
        _response(_sandbox("sbx_bad", status="failed")))
    _install(monkeypatch, failed)
    with pytest.raises(RuntimeError, match="failed"):
        await provider.connect("sbx_bad", timeout=5)


async def test_sandcovery_pause_kill_set_timeout_and_ping(monkeypatch):
    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/pause", _response(_sandbox("sbx_abc", status="paused")))
    fake.on("DELETE", "/api/v1/sandboxes/sbx_abc", _response(_sandbox("sbx_abc")))
    fake.on("DELETE", "/api/v1/sandboxes/sbx_missing",
            _response({"error": "not_found", "message": "missing"}, status=404))
    fake.on("GET", "/api/v1/sandboxes/sbx_abc", _response(_sandbox("sbx_abc")))
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/extend", _response(_sandbox("sbx_abc", ttl_seconds=1200)))
    fake.on("GET", "/api/v1/sandboxes", _response({
        "data": [_sandbox("sbx_one")], "next_cursor": None,
    }))
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="k",
                               base_url="https://www.sandcovery.com")
    provider = SandcoverySandboxProvider({"api_key": "k"})

    await handle.pause()
    await handle.kill()
    assert await provider.kill_id("sbx_missing") is True
    assert await provider.ping() == "1 sandbox(es) in the account"

    # A little less than 600 s left → extend to current TTL + the shortfall.
    now = datetime.now(timezone.utc)
    expiring = _sandbox("sbx_abc", ttl_seconds=600,
                        expires_at=(now + timedelta(seconds=100)).isoformat())
    fake2 = FakeSandcovery()
    fake2.on("GET", "/api/v1/sandboxes/sbx_abc", _response(expiring))
    fake2.on("POST", "/api/v1/sandboxes/sbx_abc/extend", _response(expiring))
    _install(monkeypatch, fake2)
    await provider.set_timeout("sbx_abc", timeout=600)
    extend = fake2.find("POST", "/api/v1/sandboxes/sbx_abc/extend")[0]
    assert 1098 <= extend["json"]["ttl_seconds"] <= 1102

    # The sandbox already has enough lifetime left: no extend call.
    fake3 = FakeSandcovery()
    fake3.on("GET", "/api/v1/sandboxes/sbx_abc",
             _response(_sandbox("sbx_abc", ttl_seconds=3600)))
    _install(monkeypatch, fake3)
    await provider.set_timeout("sbx_abc", timeout=600)
    assert fake3.find("POST", "/api/v1/sandboxes/sbx_abc/extend") == []


async def test_sandcovery_pause_unsupported_and_kill_not_found(monkeypatch):
    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/pause",
            _response({"error": "unsupported", "message": "provider cannot pause"}, status=422))
    _install(monkeypatch, fake)
    handle = SandcoverySandbox("sbx_abc", api_key="k",
                               base_url="https://www.sandcovery.com")
    with pytest.raises(Unsupported):
        await handle.pause()

    fake = FakeSandcovery()
    fake.on("DELETE", "/api/v1/sandboxes/sbx_gone",
            _response({"error": "not_found", "message": "missing"}, status=404))
    _install(monkeypatch, fake)
    provider = SandcoverySandboxProvider({"api_key": "k"})
    assert await provider.kill_id("sbx_gone") is True


async def test_sandcovery_orphan_sweep_skips_referenced_young_and_foreign(monkeypatch):
    from ankacloud.instance import name_tag

    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    young = datetime.now(timezone.utc).isoformat()
    own = f"ankacloud-{name_tag('inst-a')}"
    other = f"ankacloud-{name_tag('inst-b')}"
    fake = FakeSandcovery()
    fake.on("GET", "/api/v1/sandboxes", _response({
        "data": [
            _sandbox("sbx_old", created_at=old, name=f"{own}-aaaaaaaa"),
            _sandbox("sbx_ref", created_at=old, name=f"{own}-bbbbbbbb"),
            _sandbox("sbx_young", created_at=young, name=f"{own}-cccccccc"),
            _sandbox("sbx_foreign", created_at=old, name="my-own-box"),
            _sandbox("sbx_other_instance", created_at=old, name=f"{other}-dddddddd"),
            _sandbox("sbx_legacy", created_at=old, name="ankacloud-legacy"),
            _sandbox("sbx_dead", created_at=old, name=f"{own}-eeeeeeee", status="destroyed"),
        ],
        "next_cursor": None,
    }))
    _install(monkeypatch, fake)
    provider = SandcoverySandboxProvider({"api_key": "k"}, instance_id="inst-a")

    orphans = await provider.list_unreferenced({"sbx_ref"}, min_age=900)
    assert orphans == ["sbx_old"]

    fake.on("DELETE", "/api/v1/sandboxes/sbx_old", _response(_sandbox("sbx_old")))
    assert await provider.kill_all(["sbx_old", "sbx_gone"]) == 1


async def test_sandcovery_orphan_sweep_skips_without_an_instance_id(monkeypatch):
    from ankacloud.instance import name_tag

    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    fake = FakeSandcovery()
    fake.on("GET", "/api/v1/sandboxes", _response({
        "data": [_sandbox("sbx_old", created_at=old,
                          name=f"ankacloud-{name_tag('inst-a')}-aaaaaaaa")],
        "next_cursor": None,
    }))
    _install(monkeypatch, fake)
    provider = SandcoverySandboxProvider({"api_key": "k"})
    assert await provider.list_unreferenced(set(), min_age=900) == []
    assert fake.find("GET", "/api/v1/sandboxes") == []


async def test_sandcovery_create_tags_the_name_with_the_instance_id(monkeypatch):
    from ankacloud.instance import name_tag

    fake = FakeSandcovery()
    fake.on("POST", "/api/v1/sandboxes", _response(_sandbox("sbx_abc"), status=201))
    fake.on("POST", "/api/v1/sandboxes/sbx_abc/exec", _response({
        "stdout": "", "stderr": "", "exit_code": 0, "duration_ms": 1, "timed_out": False,
    }))
    fake.on("PUT", "/api/v1/sandboxes/sbx_abc/files/content", _response({
        "name": "file", "path": "/home/user/file", "size_bytes": 1,
        "type": "file", "modified_at": None,
    }))
    _install(monkeypatch, fake)
    provider = SandcoverySandboxProvider({"api_key": "ak_x"}, instance_id="inst-a")
    await provider.create(envs={"ANKA_API_KEY": "k"}, timeout=600, config_toml="")
    body = fake.find("POST", "/api/v1/sandboxes")[0]["json"]
    assert body["name"].startswith(f"ankacloud-{name_tag('inst-a')}-")
