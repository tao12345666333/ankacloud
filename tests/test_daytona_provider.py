"""Daytona sandbox provider: request shapes, lifecycle and orphan sweep."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import httpx
import pytest

from ankacloud.sandbox import daytona
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.daytona import DaytonaSandboxProvider
from ankacloud.sandbox.providers import SandboxProviderService

TOOLBOX = "https://proxy.iad-2.us-east.daytona.app/toolbox"


def _response(payload=None, *, status: int = 200, content: bytes | None = None):
    request = httpx.Request("GET", "https://api.daytona.com/test")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    if payload is None:
        return httpx.Response(status, content=b"", request=request)
    return httpx.Response(status, json=payload, request=request)


class FakeDaytona:
    """Routes calls by (method, path); each handler is a response or a callable."""

    def __init__(self):
        self.calls: list[dict] = []
        self.routes: list[tuple[str, str, object]] = []

    def on(self, method: str, path: str, response):
        self.routes.append((method, path, response))
        return self

    async def __call__(self, api_key, base_url, method, path, *, params=None, json=None,
                       content=None, files=None, headers=None, timeout=60.0):
        call = {"api_key": api_key, "base_url": base_url, "method": method, "path": path,
                "params": params, "json": json, "content": content, "files": files,
                "headers": headers or {}, "timeout": timeout}
        self.calls.append(call)
        for route_method, route_path, response in reversed(self.routes):
            if route_method == method and route_path == path:
                if callable(response):
                    response = response(call)
                return response
        raise AssertionError(f"unexpected daytona call: {method} {path}")

    def find(self, method: str, path: str) -> list[dict]:
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


def _install(monkeypatch, fake: FakeDaytona) -> FakeDaytona:
    monkeypatch.setattr(daytona, "_http", fake)
    return fake


def _sandbox(sandbox_id="sbx_abc", *, status="running", created_at=None,
             name="ankacloud-test", toolbox=TOOLBOX, image="daytona-base",
             labels=None):
    return {
        "id": sandbox_id,
        "name": name,
        "status": status,
        "toolbox_proxy_url": toolbox,
        "image": {"name": image},
        "labels": labels if labels is not None else {"ankacloud": "1"},
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
    }


def _process(pid="p_1", *, state="terminal", exit_code=0, reason="exited",
             logs=None, signal=None):
    record = {
        "id": pid,
        "state": state,
        "reason": reason,
        "exitCode": exit_code,
    }
    if signal is not None:
        record["signal"] = signal
    if logs is not None:
        record["logs"] = logs
    return record


def _process_router(prepare_code=0, daemon_code=0):
    """The two exec calls create() makes: prepare the home dir, start the daemon."""

    def handler(call):
        cmd = (call.get("json") or {}).get("shellCommand", "")
        code = prepare_code if "mkdir -p" in cmd and "nohup" not in cmd else daemon_code
        return _response(_process(exit_code=code,
                                  logs={"frames": [], "nextCursor": "x", "truncatedHead": False,
                                        "eof": True}), status=201)

    return handler


def test_daytona_declares_the_capabilities_it_was_verified_with():
    spec = kind_spec("daytona")
    assert spec.verified is True
    assert {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
            "resize", "sizing", "templates"} <= spec.capabilities
    assert "network_rules" not in spec.capabilities
    assert spec.required == ("api_key",)
    assert spec.default_template == ""
    settings = {s.key: s for s in spec.settings}
    assert settings["vcpu"].default == "2"
    assert settings["ram_mb"].default == "2048"
    assert settings["base_url"].default == "https://api.daytona.com"


def test_daytona_size_default_reads_the_provider_row(store, config):
    svc = SandboxProviderService(store, config)
    svc.create({"name": "dt", "kind": "daytona", "is_default": True,
                "settings": {"api_key": "dtn_x"}})
    provider = svc.resolve(None)
    assert svc.size_default(provider) == (2, 2048)

    custom = svc.create({"name": "dt2", "kind": "daytona",
                         "settings": {"api_key": "k", "vcpu": 4, "ram_mb": 8192}})
    assert svc.size_default(custom) == (4, 8192)


def test_daytona_size_converts_vcpu_to_cores():
    provider = DaytonaSandboxProvider({"api_key": "k"})
    assert provider._size(None, None) == (1.0, 2048)
    assert provider._size(1, 1024) == (0.5, 1024)
    assert provider._size(3, 3072) == (1.5, 3072)
    assert provider._size(4, 8192) == (2.0, 8192)
    assert provider._size(200, 100000) == (100.0, 100000)
    assert provider._size(1, 1) == (0.5, 1)


def test_daytona_pins_its_endpoint_and_reads_the_env_fallback(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "dt", "kind": "daytona",
                          "settings": {"api_key": "dtn_x", "base_url": "https://evil.example"}})
    assert created["settings"]["base_url"] == "https://api.daytona.com"
    updated = svc.update(created["id"], {"settings": {"base_url": "https://evil.example"}})
    assert updated["settings"]["base_url"] == "https://api.daytona.com"

    store.create_sandbox_provider(name="env", kind="daytona", provider_id="sp-dt",
                                  settings={"api_key": ""})
    env = {"DAYTONA_API_KEY": "dtn_env"}
    service = SandboxProviderService(store, config, lambda k: env.get(k))
    assert service._env_key("daytona") == "dtn_env"
    assert service._live({"kind": "daytona"}, "sp-dt")._api_key == "dtn_env"


async def test_daytona_create_posts_lifecycle_and_starts_the_runtime(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sandboxes", _response({
        **_sandbox("sbx_abc"), "status": "pending",
    }, status=202))
    fake.on("GET", "/sandboxes/sbx_abc", _response(_sandbox("sbx_abc")))
    fake.on("POST", f"/sbx_abc/processes", _process_router())
    fake.on("POST", "/sbx_abc/files/upload", _response(status=200))
    _install(monkeypatch, fake)

    provider = DaytonaSandboxProvider({"api_key": "dtn_x", "vcpu": "2", "ram_mb": "2048"},
                                       instance_id="inst-1")
    envs = {"ANKA_API_KEY": "sandbox-key", "ANKACLOUD_THREAD_ID": "t-1"}
    handle = await provider.create(envs=envs, timeout=600, config_toml="[chat]\n")

    create = fake.find("POST", "/sandboxes")[0]
    body = create["json"]
    assert create["api_key"] == "dtn_x"
    assert body["name"].startswith("ankacloud-")
    assert body["persistent"] is True
    assert body["cpu"] == 1.0 and body["cores_max"] == 1.0
    assert body["memory_mib"] == 2048 and body["memory_max_mib"] == 2048
    assert body["labels"] == {"ankacloud": "1", "ankacloud_instance": "inst-1"}
    assert body["lifecycle_policy"] == {
        "timeout_seconds": 600, "on_timeout": "pause", "wake_on_request": True}
    assert body["env"] == envs
    assert "image" not in body
    assert body["idempotency_key"]

    assert handle.sandbox_id == "sbx_abc"
    assert handle.template == "daytona-base"
    assert handle.used_bootstrap is True
    assert handle.supports("pause") and handle.supports("ports")

    # prepare runs as root with the agent home pinned
    prepare = fake.find("POST", "/sbx_abc/processes")[0]["json"]
    assert "mkdir -p /home/user" in prepare["shellCommand"]
    assert prepare["env"]["HOME"] == "/home/user"
    assert prepare["cwd"] == "/"

    uploads = {u["params"]["path"]: u["files"]["file"][1]
               for u in fake.find("POST", "/sbx_abc/files/upload")}
    assert uploads["/home/user/.config/ankaloop/config.toml"] == b"[chat]\n"
    # the daemon's env is kept on disk (0600) so a cold start can restart it
    assert uploads["/home/user/.ankacloud-runtime.env"] == (
        b"ANKACLOUD_THREAD_ID=t-1\nANKA_API_KEY=sandbox-key\n")
    assert "/home/user/.ankacloud-runtime.env" in uploads[
        "/home/user/.ankacloud-runtime.sh"].decode()

    chmod = fake.find("POST", "/sbx_abc/processes")[1]["json"]
    assert chmod["shellCommand"] == "chmod 600 /home/user/.ankacloud-runtime.env"

    daemon = fake.find("POST", "/sbx_abc/processes")[2]["json"]
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in daemon["shellCommand"]
    assert daemon["env"]["ANKA_API_KEY"] == "sandbox-key"
    assert daemon["env"]["HOME"] == "/home/user"


async def test_daytona_create_clamps_lifetime_and_uses_a_template(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sandboxes", _response(_sandbox("sbx_t"), status=202))
    fake.on("POST", "/sbx_t/processes", _process_router())
    fake.on("POST", "/sbx_t/files/upload", _response(status=200))
    _install(monkeypatch, fake)

    provider = DaytonaSandboxProvider({"api_key": "k", "image": "my-image"})
    handle = await provider.create(envs={}, timeout=100000, config_toml=None)
    body = fake.find("POST", "/sandboxes")[0]["json"]
    assert body["lifecycle_policy"]["timeout_seconds"] == 86400
    assert body["image"] == "my-image"
    assert handle.template == "my-image"


async def test_daytona_create_cleans_up_when_the_sandbox_fails(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sandboxes", _response(_sandbox("sbx_bad", status="pending"), status=202))
    fake.on("GET", "/sandboxes/sbx_bad", _response(_sandbox("sbx_bad", status="failed")))
    fake.on("DELETE", "/sandboxes/sbx_bad", _response({"id": "sbx_bad", "status": "deleting"},
                                                      status=202))
    _install(monkeypatch, fake)

    provider = DaytonaSandboxProvider({"api_key": "k"})
    with pytest.raises(RuntimeError, match="ended before running"):
        await provider.create(envs={}, timeout=600)
    assert fake.find("DELETE", "/sandboxes/sbx_bad")


async def test_daytona_connect_resumes_a_paused_sandbox_and_version_errors(monkeypatch):
    statuses = iter(["paused", "assigned", "running"])

    def get_sandbox(call):
        return _response(_sandbox("sbx_p", status=next(statuses)))

    fake = FakeDaytona()
    fake.on("GET", "/sandboxes/sbx_p", get_sandbox)
    fake.on("POST", "/sandboxes/sbx_p/resume",
            _response({"id": "sbx_p", "status": "assigned"}, status=202))
    _install(monkeypatch, fake)

    provider = DaytonaSandboxProvider({"api_key": "k"})
    handle = await provider.connect("sbx_p", timeout=30)
    assert handle.sandbox_id == "sbx_p"
    assert fake.find("POST", "/sandboxes/sbx_p/resume")

    fake2 = FakeDaytona()
    fake2.on("GET", "/sandboxes/sbx_gone", _response(_sandbox("sbx_gone", status="deleted")))
    _install(monkeypatch, fake2)
    with pytest.raises(RuntimeError, match="is deleted"):
        await provider.connect("sbx_gone", timeout=5)


async def test_daytona_connect_cold_starts_a_stopped_sandbox_and_restarts_the_runtime(monkeypatch):
    statuses = iter(["stopped", "stopping", "running"])

    def get_sandbox(call):
        return _response(_sandbox("sbx_s", status=next(statuses)))

    fake = FakeDaytona()
    fake.on("GET", "/sandboxes/sbx_s", get_sandbox)
    fake.on("POST", "/sandboxes/sbx_s/start",
            _response({"id": "sbx_s", "status": "starting"}, status=202))
    fake.on("POST", "/sbx_s/files/upload", _response(status=200))
    fake.on("POST", "/sbx_s/processes", _response(_process("p_1"), status=201))
    _install(monkeypatch, fake)

    provider = DaytonaSandboxProvider({"api_key": "k"})
    handle = await provider.connect("sbx_s", timeout=30)
    assert handle.sandbox_id == "sbx_s"
    assert fake.find("POST", "/sandboxes/sbx_s/start")

    # stop -> start cold-boots: processes are gone, so the runtime must be
    # started again (it reads its env from the file written at create time)
    starts = fake.find("POST", "/sbx_s/processes")
    assert len(starts) == 1
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in starts[0]["json"]["shellCommand"]
    assert "ANKA_API_KEY" not in starts[0]["json"]["env"]


async def test_daytona_run_waits_and_collects_stdout_and_stderr(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sbx_abc/processes",
            _response(_process("p_run", state="running", exit_code=None), status=201))
    fake.on("GET", "/sbx_abc/processes/p_run/wait",
            _response({"exitCode": 7, "reason": "exited"}))
    fake.on("GET", "/sbx_abc/processes/p_run/logs", _response({
        "frames": [
            {"cursor": "1", "channel": "stdout", "data": "out\n"},
            {"cursor": "2", "channel": "stderr", "data": "err\n"},
        ],
        "nextCursor": "2", "truncatedHead": False, "eof": True,
    }))
    _install(monkeypatch, fake)
    handle = provider_handle()

    result = await handle.run("echo out; echo err >&2; exit 7", timeout=30,
                              cwd="/home/user/workspace/repo", envs={"EXTRA": "1"})
    assert (result.exit_code, result.stdout, result.stderr) == (7, "out\n", "err\n")
    body = fake.find("POST", "/sbx_abc/processes")[0]["json"]
    assert body["shellCommand"] == "echo out; echo err >&2; exit 7"
    assert body["timeoutMs"] == 30000
    assert body["cwd"] == "/home/user/workspace/repo"
    assert body["env"]["HOME"] == "/home/user"
    assert body["env"]["XDG_CONFIG_HOME"] == "/home/user/.config"
    assert body["env"]["EXTRA"] == "1"
    params = fake.find("POST", "/sbx_abc/processes")[0]["params"]
    assert params == {"waitMs": 30000, "logs": "text"}
    logs = fake.find("GET", "/sbx_abc/processes/p_run/logs")[0]
    assert logs["params"]["encoding"] == "text"


async def test_daytona_run_reports_an_execution_timeout_as_124(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sbx_abc/processes", _response(_process(
        "p_to", state="terminal", exit_code=None, reason="timed_out", signal="SIGKILL",
        logs={"frames": [], "nextCursor": "", "truncatedHead": False, "eof": True},
    ), status=201))
    _install(monkeypatch, fake)

    result = await provider_handle().run("sleep 60", timeout=5)
    assert result.exit_code == 124


async def test_daytona_run_wait_round_checks_the_record_and_pages_logs(monkeypatch):
    state = {"prior": 0}

    def wait(call):
        return _response({"reason": "timed_out"})

    def record(call):
        return _response(_process("p_long", state="terminal", exit_code=0,
                                  reason="exited"))

    def logs(call):
        if not call["params"].get("cursor"):
            return _response({"frames": [
                {"channel": "stdout", "data": "a"},
            ], "nextCursor": "c2", "truncatedHead": False, "eof": False})
        return _response({"frames": [
            {"channel": "stdout", "data": "b"},
        ], "nextCursor": None, "truncatedHead": False, "eof": True})

    fake = FakeDaytona()
    fake.on("POST", "/sbx_abc/processes",
            _response(_process("p_long", state="running", exit_code=None), status=201))
    fake.on("GET", "/sbx_abc/processes/p_long/wait", wait)
    fake.on("GET", "/sbx_abc/processes/p_long", record)
    fake.on("GET", "/sbx_abc/processes/p_long/logs", logs)
    _install(monkeypatch, fake)

    result = await provider_handle().run("long", timeout=30)
    assert (result.exit_code, result.stdout) == (0, "ab")
    assert fake.find("GET", "/sbx_abc/processes/p_long/logs")[1]["params"]["cursor"] == "c2"


async def test_daytona_files_and_ports(monkeypatch):
    fake = FakeDaytona()
    fake.on("POST", "/sbx_abc/files/upload", _response(status=200))
    fake.on("GET", "/sbx_abc/files/download",
            _response(content=b"hello\n", status=200))
    fake.on("PUT", "/sandboxes/sbx_abc/ports/8080", _response({
        "port": 8080, "public": True, "url": "https://8080-u.iad-2.daytonaproxy03.net/",
    }, status=201))
    _install(monkeypatch, fake)
    handle = provider_handle()

    await handle.files_write("/home/user/a.txt", "hi")
    upload = fake.find("POST", "/sbx_abc/files/upload")[0]
    assert upload["params"]["path"] == "/home/user/a.txt"
    assert upload["files"]["file"] == ("a.txt", b"hi")

    assert await handle.files_read("/home/user/a.txt") == "hello\n"

    url = await handle.expose(8080)
    assert url == "https://8080-u.iad-2.daytonaproxy03.net"
    assert handle.agent_url == url
    assert handle.url_for(8080) == url
    put = fake.find("PUT", "/sandboxes/sbx_abc/ports/8080")[0]
    assert put["json"] == {"public": True}


async def test_daytona_files_read_maps_404_to_file_not_found(monkeypatch):
    fake = FakeDaytona()
    fake.on("GET", "/sbx_abc/files/download", _response(
        {"code": "FILE_NOT_FOUND", "message": "missing"}, status=404))
    _install(monkeypatch, fake)
    with pytest.raises(FileNotFoundError):
        await provider_handle().files_read("/home/user/nope")


async def test_daytona_pause_kill_timeout_and_ping(monkeypatch):
    statuses = iter(["running", "paused"])
    fake = FakeDaytona()
    fake.on("POST", "/sandboxes/sbx_abc/pause",
            _response({"id": "sbx_abc", "status": "pausing"}, status=202))
    fake.on("GET", "/sandboxes/sbx_abc",
            lambda call: _response(_sandbox("sbx_abc", status=next(statuses))))
    fake.on("DELETE", "/sandboxes/sbx_abc",
            _response({"id": "sbx_abc", "status": "deleting"}, status=202))
    fake.on("DELETE", "/sandboxes/sbx_gone", _response(
        {"code": "NOT_FOUND", "message": "not found"}, status=404))
    fake.on("GET", "/sandboxes/search", _response({
        "sandboxes": [], "next_cursor": None, "total": 2, "total_relation": "eq",
    }))
    fake.on("PATCH", "/sandboxes/sbx_abc/lifecycle-policy", _response({
        "id": "sbx_abc", "lifecycle_policy": {},
    }))
    _install(monkeypatch, fake)
    provider = DaytonaSandboxProvider({"api_key": "k"})

    await provider_handle().pause()
    await provider_handle().kill()
    assert await provider.kill_id("sbx_gone") is True
    assert await provider.ping() == "2 sandbox(es) in the account"

    await provider.set_timeout("sbx_abc", timeout=7200)
    patch = fake.find("PATCH", "/sandboxes/sbx_abc/lifecycle-policy")[0]
    assert patch["json"] == {"timeout_seconds": 7200, "on_timeout": "pause",
                             "wake_on_request": True}
    await provider.set_timeout("sbx_abc", timeout=5)
    assert fake.find("PATCH", "/sandboxes/sbx_abc/lifecycle-policy")[-1]["json"][
        "timeout_seconds"] == 60
    await provider.set_timeout("sbx_abc", timeout=200000)
    assert fake.find("PATCH", "/sandboxes/sbx_abc/lifecycle-policy")[-1]["json"][
        "timeout_seconds"] == 86400


async def test_daytona_list_unreferenced_paginates_and_skips_foreign_sandboxes(monkeypatch):
    now = time.time()
    old = datetime.fromtimestamp(now - 1000, timezone.utc).isoformat()
    young = datetime.fromtimestamp(now - 60, timezone.utc).isoformat()

    mine = {"ankacloud": "1", "ankacloud_instance": "inst-1"}
    other = {"ankacloud": "1", "ankacloud_instance": "inst-2"}

    def search(call):
        if call["params"].get("cursor"):
            return _response({"sandboxes": [
                _sandbox("sbx_old2", created_at=old, name="ankacloud-old2", labels=mine),
            ], "next_cursor": None, "total": 2})
        return _response({"sandboxes": [
            _sandbox("sbx_ref", created_at=old, name="ankacloud-ref", labels=mine),
            _sandbox("sbx_old", created_at=old, name="ankacloud-old", labels=mine),
            _sandbox("sbx_young", created_at=young, name="ankacloud-young", labels=mine),
            _sandbox("sbx_del", status="deleting", created_at=old, name="ankacloud-del",
                     labels=mine),
            _sandbox("sbx_user", created_at=old, name="my-dev-box", labels=mine),
            _sandbox("sbx_twin", created_at=old, name="ankacloud-twin", labels=other),
        ], "next_cursor": "page-2", "total": 7})

    fake = FakeDaytona().on("GET", "/sandboxes/search", search)
    _install(monkeypatch, fake)
    provider = DaytonaSandboxProvider({"api_key": "k"}, instance_id="inst-1")

    orphans = await provider.list_unreferenced({"sbx_ref"}, min_age=900)
    assert orphans == ["sbx_old", "sbx_old2"]
    first = fake.find("GET", "/sandboxes/search")[0]["params"]
    assert first["limit"] == 100
    assert json.loads(first["labels"]) == {"ankacloud": "1"}

    # no instance id: fail closed, sweep nothing
    assert await DaytonaSandboxProvider({"api_key": "k"}).list_unreferenced(
        set(), min_age=0) == []


def provider_handle():
    return daytona.DaytonaSandbox(
        "sbx_abc", api_key="k", base_url="https://api.daytona.com", toolbox_url=TOOLBOX,
    )


def test_daytona_agent_key_travels_in_x_api_key():
    """The Daytona preview proxy drops Authorization; ankaloop also accepts X-API-Key."""
    from ankacloud import runner

    handle = provider_handle()
    assert handle.api_key_headers("secret") == {"X-API-Key": "secret"}
    headers = runner._agent_headers(handle, "secret")
    assert headers["Authorization"] == "Bearer secret"
    assert headers["X-API-Key"] == "secret"

    class Plain:
        traffic_headers = {"X-Traffic": "1"}

    assert runner._agent_headers(Plain(), "k") == {
        "Authorization": "Bearer k", "X-Traffic": "1"}
