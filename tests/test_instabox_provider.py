"""InstaBox sandbox provider: request shapes, lifecycle and orphan sweep."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx
import pytest

from ankacloud.instance import INSTANCE_TAG
from ankacloud.sandbox import instabox
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.instabox import InstaboxSandbox, InstaboxSandboxProvider
from ankacloud.sandbox.providers import SandboxProviderService


def _response(payload=None, *, status: int = 200, content: bytes | None = None):
    request = httpx.Request("GET", "https://api.instabox.sh/test")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    if payload is None:
        return httpx.Response(status, content=b"", request=request)
    return httpx.Response(status, json=payload, request=request)


class FakeInstabox:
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
        raise AssertionError(f"unexpected instabox call: {method} {path}")

    def find(self, method: str, path: str) -> list[dict]:
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


def _install(monkeypatch, fake: FakeInstabox) -> FakeInstabox:
    monkeypatch.setattr(instabox, "_http", fake)
    return fake


def _machine(machine_id="m_abc", *, state="running", created_at=None, template="agent-browser",
             name="ankacloud-test", metadata=None):
    return {
        "id": machine_id,
        "name": name,
        "state": state,
        "template": {"id": template, "version": "2026-12-17.t48ed459b"},
        "guestUser": "user",
        "createdAt": created_at or datetime.now(timezone.utc).isoformat(),
        "metadata": dict(metadata or {}),
    }


def test_instabox_declares_the_capabilities_it_was_verified_with():
    spec = kind_spec("instabox")
    assert spec.verified is True
    assert {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
            "resize", "sizing", "templates"} <= spec.capabilities
    assert "network_rules" not in spec.capabilities
    assert spec.required == ("api_key",)
    assert spec.default_template == "agent-browser"
    settings = {s.key: s for s in spec.settings}
    assert settings["vcpu"].default == "4"
    assert settings["ram_mb"].default == "8192"
    assert settings["base_url"].default == "https://api.instabox.sh"


def test_instabox_size_default_reads_the_provider_row(store, config):
    svc = SandboxProviderService(store, config)
    svc.create({"name": "ib", "kind": "instabox", "is_default": True,
                "settings": {"api_key": "ibk_x"}})
    provider = svc.resolve(None)
    assert svc.size_default(provider) == (4, 8192)

    custom = svc.create({"name": "ib2", "kind": "instabox",
                         "settings": {"api_key": "k", "vcpu": 8, "ram_mb": 16384}})
    assert svc.size_default(custom) == (8, 16384)


def test_instabox_pins_its_endpoint_and_reads_the_env_fallback(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "ib", "kind": "instabox",
                          "settings": {"api_key": "ibk_x", "base_url": "https://evil.example"}})
    assert created["settings"]["base_url"] == "https://api.instabox.sh"
    updated = svc.update(created["id"], {"settings": {"base_url": "https://evil.example"}})
    assert updated["settings"]["base_url"] == "https://api.instabox.sh"

    store.create_sandbox_provider(name="env", kind="instabox", provider_id="sp-ib",
                                  settings={"api_key": ""})
    env = {"INSTABOX_API_KEY": "ibk_env"}
    service = SandboxProviderService(store, config, lambda k: env.get(k))
    assert service._env_key("instabox") == "ibk_env"
    assert service._live({"kind": "instabox"}, "sp-ib")._api_key == "ibk_env"


async def test_instabox_create_posts_env_and_starts_the_runtime(monkeypatch):
    fake = FakeInstabox()
    fake.on("POST", "/v1/machines", _response({
        "id": "op-create", "machineId": "m_abc", "type": "create",
        "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-create", _response({"id": "op-create",
                                                          "state": "succeeded", "error": None}))
    fake.on("GET", "/v1/machines/m_abc", _response(_machine()))
    fake.on("POST", "/v1/machines/m_abc/exec", _response({
        "stdout": "", "stderr": "", "exitCode": 0, "timedOut": False,
    }))
    fake.on("PUT", "/v1/machines/m_abc/files", _response({"path": "/home/user/file", "size": 1}))
    _install(monkeypatch, fake)

    provider = InstaboxSandboxProvider({
        "api_key": "ibk_x", "template": "universal@2026-12-17",
        "vcpu": "4", "ram_mb": "8192",
    }, instance_id="inst-a")
    envs = {"ANKA_API_KEY": "sandbox-key", "ANKACLOUD_THREAD_ID": "t-1"}
    handle = await provider.create(envs=envs, timeout=600, config_toml="[chat]\n")

    create = fake.find("POST", "/v1/machines")[0]
    body = create["json"]
    assert create["headers"]["Idempotency-Key"]
    assert create["api_key"] == "ibk_x"
    assert body["name"].startswith("ankacloud-")
    assert body["metadata"] == {"ankacloud": "1", INSTANCE_TAG: "inst-a"}
    assert body["templateId"] == "universal"
    assert body["templateVersion"] == "2026-12-17"
    assert body["vcpus"] == 4 and body["memMiB"] == 8192
    assert body["env"] == envs
    assert body["vault"] is False
    assert body["deleteAfterSeconds"] == instabox.MACHINE_DELETE_AFTER_SECONDS

    assert handle.sandbox_id == "m_abc"
    assert handle.template == "universal@2026-12-17"

    execs = fake.find("POST", "/v1/machines/m_abc/exec")
    assert "sudo mkdir -p /home/user" in execs[0]["json"]["cmd"]
    assert "chown user:user /home/user" in execs[0]["json"]["cmd"]
    assert execs[0]["json"]["cwd"] == "/"
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in execs[-1]["json"]["cmd"]
    runtime_env = execs[-1]["json"]["envs"]
    assert runtime_env["HOME"] == "/home/user"
    assert runtime_env["XDG_CONFIG_HOME"] == "/home/user/.config"
    assert runtime_env["ANKA_API_KEY"] == "sandbox-key"

    writes = fake.find("PUT", "/v1/machines/m_abc/files")
    config_writes = [w for w in writes
                     if w["params"]["path"] == "/home/user/.config/ankaloop/config.toml"]
    assert config_writes and config_writes[0]["content"] == b"[chat]\n"
    assert config_writes[0]["params"]["parents"] == "true"
    # the daemon's env is kept on the machine (0600) so a cold start can
    # restart it; the runtime script sources that file
    env_writes = [w for w in writes
                  if w["params"]["path"] == "/home/user/.ankacloud-runtime.env"]
    assert env_writes and env_writes[0]["content"] == (
        b"ANKACLOUD_THREAD_ID=t-1\nANKA_API_KEY=sandbox-key\n")
    assert any("chmod 600 /home/user/.ankacloud-runtime.env" in e["json"]["cmd"]
               for e in execs)
    script_writes = [w for w in writes
                     if w["params"]["path"] == "/home/user/.ankacloud-runtime.sh"]
    assert "/home/user/.ankacloud-runtime.env" in script_writes[-1]["content"].decode()


async def test_instabox_create_kills_the_machine_when_setup_fails(monkeypatch):
    fake = FakeInstabox()
    fake.on("POST", "/v1/machines", _response({
        "id": "op-create", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-create", _response({"id": "op-create",
                                                          "state": "succeeded", "error": None}))
    fake.on("GET", "/v1/machines/m_abc", _response(_machine()))
    fake.on("POST", "/v1/machines/m_abc/exec", _response({
        "stdout": "", "stderr": "", "exitCode": 0, "timedOut": False,
    }))
    fake.on("PUT", "/v1/machines/m_abc/files", _response({"error": "boom"}, status=500))
    fake.on("DELETE", "/v1/machines/m_abc", _response({
        "id": "op-del", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-del", _response({"id": "op-del",
                                                       "state": "succeeded", "error": None}))
    _install(monkeypatch, fake)

    provider = InstaboxSandboxProvider({"api_key": "ibk_x"})
    with pytest.raises(RuntimeError, match="500"):
        await provider.create(envs={"ANKA_API_KEY": "k"}, timeout=600)

    deletes = fake.find("DELETE", "/v1/machines/m_abc")
    assert deletes and deletes[0]["headers"]["X-Confirm-Delete"] == "m_abc"


async def test_instabox_run_pins_home_and_caps_the_exec_timeout(monkeypatch):
    fake = FakeInstabox()
    fake.on("POST", "/v1/machines/m_abc/exec", _response({
        "stdout": "out", "stderr": "err", "exitCode": 7, "timedOut": False,
    }))
    _install(monkeypatch, fake)
    handle = InstaboxSandbox("m_abc", api_key="ibk_x", base_url="https://api.instabox.sh")

    result = await handle.run("echo hi", timeout=900, cwd="/tmp", envs={"FOO": "bar"})

    assert (result.exit_code, result.stdout, result.stderr) == (7, "out", "err")
    call = fake.find("POST", "/v1/machines/m_abc/exec")[0]
    body = call["json"]
    assert body["timeoutSeconds"] == instabox.MAX_EXEC_SECONDS == 600
    assert body["cwd"] == "/tmp"
    assert body["envs"] == {"FOO": "bar", "HOME": "/home/user",
                            "XDG_CONFIG_HOME": "/home/user/.config"}

    await handle.run("pwd")
    assert fake.find("POST", "/v1/machines/m_abc/exec")[-1]["json"]["cwd"] == "/home/user"


async def test_instabox_files_write_and_read(monkeypatch):
    fake = FakeInstabox()
    fake.on("PUT", "/v1/machines/m_abc/files", _response({"size": 3}))
    fake.on("GET", "/v1/machines/m_abc/files/content", _response(content=b"hello"))
    _install(monkeypatch, fake)
    handle = InstaboxSandbox("m_abc", api_key="k", base_url="https://api.instabox.sh")

    await handle.files_write("/home/user/a.txt", "abc")
    write = fake.find("PUT", "/v1/machines/m_abc/files")[0]
    assert write["params"] == {"path": "/home/user/a.txt", "parents": "true"}
    assert write["content"] == b"abc"
    assert write["headers"]["Content-Type"] == "application/octet-stream"

    assert await handle.files_read("/home/user/a.txt") == "hello"

    fake.on("GET", "/v1/machines/m_abc/files/content",
            _response({"error": {"code": "not_found", "message": "missing"}}, status=404))
    with pytest.raises(FileNotFoundError):
        await handle.files_read("/home/user/missing")


async def test_instabox_expose_publishes_and_remembers_the_url(monkeypatch):
    fake = FakeInstabox()
    fake.on("POST", "/v1/machines/m_abc/ports", _response({
        "port": 8080, "url": "https://8080-abc.instabox.tech",
    }))
    _install(monkeypatch, fake)
    handle = InstaboxSandbox("m_abc", api_key="k", base_url="https://api.instabox.sh")

    assert handle.agent_url is None and handle.url_for(8080) is None
    url = await handle.expose(8080)
    assert url == "https://8080-abc.instabox.tech"
    assert handle.agent_url == url
    assert handle.url_for(8080) == url and handle.url_for(3000) is None
    assert fake.find("POST", "/v1/machines/m_abc/ports")[0]["json"] == {"port": 8080}


async def test_instabox_connect_resumes_a_suspended_machine(monkeypatch):
    fake = FakeInstabox()
    machines = iter([_machine(state="suspended"), _machine(state="running")])
    fake.on("GET", "/v1/machines/m_abc", lambda call: _response(next(machines)))
    fake.on("POST", "/v1/machines/m_abc/resume", _response({
        "id": "op-resume", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-resume", _response({"id": "op-resume",
                                                          "state": "succeeded", "error": None}))
    _install(monkeypatch, fake)

    provider = InstaboxSandboxProvider({"api_key": "k"})
    handle = await provider.connect("m_abc", timeout=60)

    assert handle.sandbox_id == "m_abc"
    assert fake.find("POST", "/v1/machines/m_abc/resume")[0]["headers"]["Idempotency-Key"]

    failed = FakeInstabox().on("GET", "/v1/machines/m_bad", _response(_machine("m_bad", state="failed")))
    _install(monkeypatch, failed)
    with pytest.raises(RuntimeError, match="failed"):
        await provider.connect("m_bad", timeout=5)


async def test_instabox_connect_starts_a_stopped_machine_and_restarts_the_runtime(monkeypatch):
    fake = FakeInstabox()
    machines = iter([_machine(state="stopped"), _machine(state="starting"),
                     _machine(state="running")])
    fake.on("GET", "/v1/machines/m_abc", lambda call: _response(next(machines)))
    fake.on("POST", "/v1/machines/m_abc/start", _response({
        "id": "op-start", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-start", _response({"id": "op-start",
                                                          "state": "succeeded", "error": None}))
    fake.on("PUT", "/v1/machines/m_abc/files", _response({"path": "/home/user/file", "size": 1}))
    fake.on("POST", "/v1/machines/m_abc/exec", _response({
        "stdout": "", "stderr": "", "exitCode": 0, "timedOut": False,
    }))
    _install(monkeypatch, fake)

    provider = InstaboxSandboxProvider({"api_key": "k"})
    handle = await provider.connect("m_abc", timeout=60)

    assert handle.sandbox_id == "m_abc"
    assert fake.find("POST", "/v1/machines/m_abc/start")[0]["headers"]["Idempotency-Key"]
    # stop -> start boots fresh: processes end, so the runtime must be started
    # again (it reads its env from the file written at create time)
    execs = fake.find("POST", "/v1/machines/m_abc/exec")
    assert len(execs) == 1
    assert "nohup bash /home/user/.ankacloud-runtime.sh" in execs[0]["json"]["cmd"]
    assert "ANKA_API_KEY" not in execs[0]["json"]["envs"]


async def test_instabox_pause_kill_set_timeout_and_ping(monkeypatch):
    fake = FakeInstabox()
    fake.on("POST", "/v1/machines/m_abc/suspend", _response({
        "id": "op-suspend", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-suspend", _response({"id": "op-suspend",
                                                           "state": "succeeded", "error": None}))
    fake.on("DELETE", "/v1/machines/m_abc", _response({
        "id": "op-del", "machineId": "m_abc", "state": "queued", "error": None,
    }, status=202))
    fake.on("GET", "/v1/operations/op-del", _response({"id": "op-del",
                                                       "state": "succeeded", "error": None}))
    fake.on("DELETE", "/v1/machines/m_gone", _response(
        {"error": {"code": "not_found", "message": "gone"}}, status=404))
    fake.on("PUT", "/v1/machines/m_abc/activity-leases/ankacloud-turn",
            _response({"id": "ankacloud-turn", "machineId": "m_abc"}))
    fake.on("GET", "/v1/usage", _response({"machines": 2}))
    _install(monkeypatch, fake)

    handle = InstaboxSandbox("m_abc", api_key="k", base_url="https://api.instabox.sh")
    provider = InstaboxSandboxProvider({"api_key": "k"})

    await handle.pause()
    assert fake.find("POST", "/v1/machines/m_abc/suspend")[0]["headers"]["Idempotency-Key"]

    assert await provider.kill_id("m_abc") is True
    delete = fake.find("DELETE", "/v1/machines/m_abc")[0]
    assert delete["headers"]["X-Confirm-Delete"] == "m_abc"
    assert delete["headers"]["Idempotency-Key"]
    assert await provider.kill_id("m_gone") is True
    assert await provider.ping() == "2 machine(s) in the account"

    await provider.set_timeout("m_abc", timeout=7200)
    lease = fake.find("PUT", "/v1/machines/m_abc/activity-leases/ankacloud-turn")[0]
    assert lease["json"] == {"ttlSeconds": 3600}
    await provider.set_timeout("m_abc", timeout=5)
    assert fake.find("PUT", "/v1/machines/m_abc/activity-leases/ankacloud-turn")[-1]["json"] == {
        "ttlSeconds": 30}
    assert lease["api_key"] == "k"


async def test_instabox_list_unreferenced_paginates_and_skips_young_machines(monkeypatch):
    now = time.time()
    old = datetime.fromtimestamp(now - 1000, timezone.utc).isoformat()
    young = datetime.fromtimestamp(now - 60, timezone.utc).isoformat()
    mine = {INSTANCE_TAG: "inst-a"}

    def list_machines(call):
        if call["params"].get("cursor"):
            return _response({"machines": [_machine("m_old2", state="suspended",
                                                    created_at=old, metadata=mine)],
                              "nextCursor": None})
        return _response({"machines": [
            _machine("m_ref", created_at=old, metadata=mine),
            _machine("m_old", created_at=old, metadata=mine),
            _machine("m_young", created_at=young, metadata=mine),
            _machine("m_deleting", state="deleting", created_at=old, metadata=mine),
            # the user's own machine must never be swept
            _machine("m_user", name="dev-box", created_at=old),
            _machine("m_noname", name="", created_at=old, metadata=mine),
            # another control plane's sandbox and a legacy untagged sandbox
            _machine("m_other", created_at=old, metadata={INSTANCE_TAG: "inst-b"}),
            _machine("m_legacy", created_at=old, metadata={"ankacloud": "1"}),
        ], "nextCursor": "page-2"})

    fake = FakeInstabox().on("GET", "/v1/machines", list_machines)
    _install(monkeypatch, fake)
    provider = InstaboxSandboxProvider(
        {"api_key": "k", "base_url": "https://api.instabox.sh"}, instance_id="inst-a")

    orphans = await provider.list_unreferenced({"m_ref"}, min_age=900)
    assert orphans == ["m_old", "m_old2"]
    assert fake.find("GET", "/v1/machines")[0]["params"]["limit"] == 100


async def test_instabox_list_unreferenced_skips_foreign_names_and_repeated_cursor(monkeypatch):
    now = time.time()
    old = datetime.fromtimestamp(now - 1000, timezone.utc).isoformat()
    mine = {INSTANCE_TAG: "inst-a"}
    machines = [
        _machine("m_old", created_at=old, metadata=mine),
        _machine("m_dup", name="ankacloud-dup", created_at=old, metadata=mine),
        _machine("m_user", name="my-devbox", created_at=old),
        _machine("m_similar", name="not-ankacloud-x", created_at=old, metadata=mine),
    ]

    def list_machines(call):
        return _response({"machines": machines, "nextCursor": "same-page"})

    fake = FakeInstabox().on("GET", "/v1/machines", list_machines)
    _install(monkeypatch, fake)
    provider = InstaboxSandboxProvider(
        {"api_key": "k", "base_url": "https://api.instabox.sh"}, instance_id="inst-a")

    assert await provider.list_unreferenced(set(), min_age=900) == ["m_old", "m_dup"]
    assert len(fake.find("GET", "/v1/machines")) == 2


async def test_instabox_orphan_sweep_skips_without_an_instance_id(monkeypatch):
    fake = FakeInstabox()
    _install(monkeypatch, fake)
    provider = InstaboxSandboxProvider({"api_key": "k", "base_url": "https://api.instabox.sh"})

    assert await provider.list_unreferenced(set(), min_age=900) == []
    assert fake.calls == []


async def test_two_control_planes_sharing_an_account_do_not_sweep_each_others_sandboxes(
        tmp_path, monkeypatch, config, store):
    """A temporary control plane with the same InstaBox key must sweep only
    sandboxes tagged with its own instance id."""
    from conftest import FakeRunner

    from ankacloud.reconciler import Reconciler
    from ankacloud.store import Store

    other_store = Store(str(tmp_path / "other-control-plane.db"))
    try:
        svc_a = SandboxProviderService(store, config, lambda k: None)
        svc_b = SandboxProviderService(other_store, config, lambda k: None)
        for svc, name in ((svc_a, "production"), (svc_b, "temporary")):
            svc.create({"name": name, "kind": "instabox", "is_default": True,
                        "settings": {"api_key": "same-account-key"}})
        inst_a, inst_b = svc_a.instance_id, svc_b.instance_id
        assert inst_a and inst_b and inst_a != inst_b

        now = time.time()
        old = datetime.fromtimestamp(now - 1000, timezone.utc).isoformat()
        machines = [
            _machine("m_a_old", created_at=old, metadata={INSTANCE_TAG: inst_a}),
            _machine("m_b_old", created_at=old, metadata={INSTANCE_TAG: inst_b}),
            _machine("m_legacy", name="ankacloud-legacy", created_at=old,
                     metadata={"ankacloud": "1"}),
            _machine("m_user", name="dev-box", created_at=old),
        ]
        fake = FakeInstabox()
        fake.on("GET", "/v1/machines", _response({"machines": machines, "nextCursor": None}))
        for mid in ("m_a_old", "m_b_old", "m_legacy"):
            op_id = f"op-del-{mid}"
            fake.on("DELETE", f"/v1/machines/{mid}", lambda call, op=op_id, mid=mid: _response(
                {"id": op, "machineId": mid, "state": "queued", "error": None}, status=202))
            fake.on("GET", f"/v1/operations/{op_id}", _response(
                {"id": op_id, "state": "succeeded", "error": None}))
        _install(monkeypatch, fake)

        # The temporary control plane sweeps first: A's and the legacy machine
        # survive; only its own old unreferenced sandbox is terminated.
        runner_b = FakeRunner(store=other_store)
        runner_b.providers = svc_b
        stats_b = await Reconciler(config, other_store, runner_b).tick()
        deletes = [c["path"] for c in fake.calls if c["method"] == "DELETE"]
        assert stats_b["orphaned"] == 1
        assert deletes == ["/v1/machines/m_b_old"]

        # Production sweeps next and terminates only its own old sandbox.
        runner_a = FakeRunner(store=store)
        runner_a.providers = svc_a
        stats_a = await Reconciler(config, store, runner_a).tick()
        deletes = [c["path"] for c in fake.calls if c["method"] == "DELETE"]
        assert stats_a["orphaned"] == 1
        assert deletes == ["/v1/machines/m_b_old", "/v1/machines/m_a_old"]
        assert "/v1/machines/m_legacy" not in deletes
    finally:
        other_store.close()
