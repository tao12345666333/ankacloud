"""KookaBox sandbox provider: request shapes, lifecycle and orphan sweep."""

from __future__ import annotations

import time

import httpx
import pytest

from ankacloud.instance import INSTANCE_TAG
from ankacloud.sandbox import kookabox
from ankacloud.sandbox.catalog import kind_spec
from ankacloud.sandbox.kookabox import KookaboxError, KookaboxSandboxProvider
from ankacloud.sandbox.providers import SandboxProviderService

ID = "7af090652d2a"
BOX = f"/v1/boxes/{ID}"
DAEMON = {"status": "running", "command": kookabox._DAEMON_COMMAND}


def _response(payload=None, *, status=200, content=None, headers=None):
    request = httpx.Request("GET", "https://api.kookabox.dev/test")
    if content is not None:
        return httpx.Response(status, content=content, headers=headers, request=request)
    return httpx.Response(status, json=payload, headers=headers, request=request)


def _failure(status, code, message="no", **kwargs):
    return _response({"error": {"code": code, "message": message}}, status=status, **kwargs)


def _box(status="running", **fields):
    return {"id": ID, "status": status, "name": "ankacloud-test", "metadata": {},
            "image": "base", "isolation": "microvm", "created_at": int(time.time()),
            "preview_url_template": f"https://{{port}}-{ID}.kookabox.app/",
            "private_previews": True, "preview_key": "pk", **fields}


class FakeKookabox:
    """Answers by (method, path); a list is used up one answer at a time."""

    def __init__(self, routes):
        self.calls: list[dict] = []
        self.routes = {
            ("POST", f"{BOX}/exec"): _response({"exit_code": 0, "stdout": "", "stderr": "",
                                               "timed_out": False}),
            ("PUT", f"{BOX}/files"): _response({"path": "/x", "size": 1}),
            ("POST", f"{BOX}/programs"): _response({"id": "p1"}, status=201),
            ("GET", f"{BOX}/programs"): _response({"data": [DAEMON]}),
            ("DELETE", BOX): _response({"id": ID}),
            **routes,
        }

    async def __call__(self, api_key, base_url, method, path, *, params=None, json=None,
                       content=None, timeout=60.0):
        self.calls.append({"api_key": api_key, "base_url": base_url, "method": method,
                           "path": path, "params": params, "json": json, "content": content})
        answer = self.routes[(method, path)]
        return answer.pop(0) if isinstance(answer, list) else answer

    def find(self, method, path):
        return [c for c in self.calls if (c["method"], c["path"]) == (method, path)]


@pytest.fixture
def install(monkeypatch):
    kookabox._recent.clear()

    def _install(**routes):
        fake = FakeKookabox({tuple(k.split(" ", 1)): v for k, v in routes.items()})
        monkeypatch.setattr(kookabox, "_http", fake)
        return fake

    yield _install
    kookabox._recent.clear()


def _provider(**settings):
    return KookaboxSandboxProvider({"api_key": "kb", **settings}, instance_id="inst-a")


def test_kookabox_declares_the_capabilities_it_was_verified_with():
    spec = kind_spec("kookabox")
    assert {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
            "resize", "sizing", "templates"} == spec.capabilities
    assert spec.required == ("api_key",)
    # a Light box has no sudo
    assert _provider().supports("shell_sudo")
    assert not _provider(isolation="gvisor").supports("shell_sudo")


def test_kookabox_pins_its_endpoint_and_reads_the_env_fallback(store, config):
    env = {"KOOKABOX_API_KEY": "kb_env"}
    svc = SandboxProviderService(store, config, lambda k: env.get(k))
    created = svc.create({"name": "kb", "kind": "kookabox", "is_default": True,
                          "settings": {"base_url": "https://evil.example"}})
    assert created["settings"]["base_url"] == "https://api.kookabox.dev"
    assert svc.size_default(svc.resolve(None)) == (1, 1024)
    assert svc._live({"kind": "kookabox"}, created["id"])._api_key == "kb_env"


async def test_kookabox_create_stores_the_env_and_starts_the_runtime(install):
    fake = install(**{"POST /v1/boxes": _response(_box(), status=201)})
    envs = {"ANKA_API_KEY": "sandbox-key", "HOME": "/elsewhere"}
    handle = await _provider(image="browser").create(
        envs=envs, timeout=600, config_toml="[chat]\n", ram_mb=2048)

    body = fake.find("POST", "/v1/boxes")[0]["json"]
    assert body["name"].startswith("ankacloud-")
    assert body["metadata"] == {"ankacloud": "1", INSTANCE_TAG: "inst-a"}
    assert body["image"] == "browser" and body["isolation"] == "microvm"
    assert body["resources"] == {"cpu": 1, "memory_mb": 2048, "disk_mb": 2048}
    assert body["private_previews"] is True
    assert body["sleep_after_seconds"] == 3600
    assert body["secrets"] == {"ANKA_API_KEY": "sandbox-key"}  # the API refuses HOME

    home = fake.find("POST", f"{BOX}/exec")[0]["json"]
    assert home["user"] == "root" and home["cwd"] == "/"
    assert "mkdir -p /home/user" in home["command"]
    writes = {c["params"]["path"]: c["content"] for c in fake.find("PUT", f"{BOX}/files")}
    assert writes["/home/user/.config/ankaloop/config.toml"] == b"[chat]\n"
    assert b"serve --host 0.0.0.0 --port 8080" in writes["/home/user/.ankacloud-runtime.sh"]
    program = fake.find("POST", f"{BOX}/programs")[0]["json"]
    assert program == {"command": kookabox._DAEMON_COMMAND, "cwd": "/home/user"}

    assert handle.sandbox_id == ID and handle.template == "base"
    assert handle.agent_url == f"https://8080-{ID}.kookabox.app"
    assert await handle.expose(3000) == f"https://3000-{ID}.kookabox.app"
    assert handle.traffic_headers == {"X-Kookabox-Skip-Warning": "1", "X-Kookabox-Key": "pk"}


async def test_kookabox_create_deletes_the_box_when_setup_fails(install):
    fake = install(**{"POST /v1/boxes": _response(_box(), status=201),
                      f"PUT {BOX}/files": _failure(502, "upstream_error")})
    with pytest.raises(KookaboxError, match="502"):
        await _provider().create(envs={}, timeout=600)
    assert fake.find("DELETE", BOX)


async def test_kookabox_run_exports_home_and_caps_the_timeout(install):
    fake = install(**{"GET " + BOX: _response(_box()), f"POST {BOX}/exec": _response(
        {"exit_code": 124, "stdout": "out", "stderr": "err", "timed_out": True})})
    handle = await _provider().connect(ID, timeout=60)
    result = await handle.run("echo hi", timeout=5000, cwd="/tmp",
                              envs={"FOO": "bar", "PATH": "/a b"})
    assert tuple(result) == (124, "out", "err")
    body = fake.find("POST", f"{BOX}/exec")[0]["json"]
    assert body["command"] == ("export PATH='/a b' HOME=/home/user "
                               "XDG_CONFIG_HOME=/home/user/.config\necho hi")
    assert body["env"] == {"FOO": "bar"}
    assert body["cwd"] == "/tmp" and body["timeout_seconds"] == 900


async def test_kookabox_files_tell_a_missing_file_from_a_missing_box(install):
    fake = install(**{"GET " + BOX: [_response(_box()), _response(_box()),
                                     _failure(404, "not_found", "Box not found.")],
                      f"GET {BOX}/files": [_response(content=b"hello"),
                                           _failure(404, "not_found"),
                                           _failure(404, "not_found"),
                                           _failure(502, "upstream_error")]})
    handle = await _provider().connect(ID, timeout=60)
    await handle.files_write("/home/user/a.txt", "abc")
    assert fake.find("PUT", f"{BOX}/files")[0]["content"] == b"abc"
    assert await handle.files_read("/home/user/a.txt") == "hello"
    with pytest.raises(FileNotFoundError):
        await handle.files_read("/home/user/missing")
    with pytest.raises(KookaboxError, match="Box not found"):
        await handle.files_read("/home/user/missing")
    with pytest.raises(KookaboxError, match="502"):
        await handle.files_read("/root/denied")


@pytest.mark.parametrize("status", ["paused", "sleeping", "stopped"])
@pytest.mark.parametrize("kept", [True, False])
async def test_kookabox_connect_starts_the_box_and_a_lost_runtime(install, status, kept):
    fake = install(**{"GET " + BOX: _response(_box(status)),
                      f"POST {BOX}/start": _response(_box()),
                      f"GET {BOX}/programs": _response(
                          {"data": [DAEMON if kept else {**DAEMON, "status": "ended"}]})})
    handle = await _provider().connect(ID, timeout=60)
    assert handle.agent_url
    assert len(fake.find("POST", f"{BOX}/start")) == 1
    assert len(fake.find("POST", f"{BOX}/programs")) == (0 if kept else 1)


async def test_kookabox_connect_reuses_a_running_box_until_it_is_paused(install):
    fake = install(**{"GET " + BOX: _response(_box()),
                      f"POST {BOX}/pause": _response(_box("paused", programs_saved=True))})
    # a provider object is built per call, so the memory is not the object's
    first = await _provider().connect(ID, timeout=60)
    await _provider().connect(ID, timeout=60)
    assert len(fake.find("GET", BOX)) == 1
    await first.pause()
    await _provider().connect(ID, timeout=60)
    assert len(fake.find("GET", BOX)) == 2


async def test_kookabox_connect_refuses_a_blocked_box(install):
    install(**{"GET " + BOX: _response(_box("blocked"))})
    with pytest.raises(RuntimeError, match="blocked"):
        await _provider().connect(ID, timeout=5)


async def test_kookabox_waits_when_rate_limited(install):
    fake = install(**{"GET /v1/boxes": [
        _failure(429, "rate_limited", headers={"Retry-After": "0"}),
        _response({"data": [_box()]}),
        _failure(429, "rate_limited", headers={"Retry-After": "600"})]})
    assert await _provider().ping() == "1 box(es) in the account"
    assert len(fake.calls) == 2
    with pytest.raises(KookaboxError, match="429"):  # too long to wait for
        await _provider().ping()


async def test_kookabox_set_timeout_counts_as_use_and_kill_is_idempotent(install):
    fake = install(**{f"DELETE {BOX}": _failure(404, "not_found")})
    await _provider().set_timeout(ID, timeout=600)
    assert fake.find("POST", f"{BOX}/exec")[0]["json"]["command"] == "true"
    assert await _provider().kill_id(ID) is True


async def test_kookabox_sweep_only_returns_this_instances_old_boxes(install):
    old = int(time.time()) - 3600
    mine = {"ankacloud": "1", INSTANCE_TAG: "inst-a"}

    def box(box_id, **fields):
        return _box(**{"id": box_id, "metadata": mine, "created_at": old, **fields})

    install(**{"GET /v1/boxes": _response({"data": [
        box("orphan"), box("used"), box("new", created_at=int(time.time())),
        box("renamed", name="mine"), box("untagged", metadata={}),
        box("other", metadata={**mine, INSTANCE_TAG: "inst-b"}),
    ]})})
    assert await _provider().list_unreferenced({"used"}, min_age=600) == ["orphan"]
    # without an instance id nothing is known to be ours
    assert await KookaboxSandboxProvider({"api_key": "kb"}).list_unreferenced(
        set(), min_age=600) == []
