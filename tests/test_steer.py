"""Steering an active turn (ankaloop PR #129) through the control plane."""

import asyncio

import httpx
import pytest

import ankacloud.runner as runner_mod
from ankacloud.runner import AgentRunner, SteerUnavailable, SteerUnsupported
from ankacloud.threads import NotSteerable
from conftest import FakeProviderService


def _patch_http(monkeypatch, handler):
    """Replace httpx.AsyncClient for the runner's one-shot steer call."""

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, json=None, headers=None):
            return handler(url, json, headers)

    monkeypatch.setattr(runner_mod.httpx, "AsyncClient", Client)


def _steerable_thread(store):
    store.create_thread(thread_id="t-steer", title="t", origin="web")
    store.update_thread("t-steer", sandbox_id="sbx-1", sandbox_state="running",
                        sandbox_api_key="key-1")
    return store.get_thread("t-steer")


async def test_runner_steer_posts_to_the_sandbox_session(config, store, monkeypatch):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    seen = []

    def handler(url, body, headers):
        seen.append((url, body, headers))
        return httpx.Response(200, json={"session_id": "t-steer", "accepted": True})

    _patch_http(monkeypatch, handler)
    assert await runner.steer(_steerable_thread(store), "Use pytest instead") is True
    assert seen == [
        ("https://fake.example/api/v1/sessions/t-steer/steer",
         {"content": "Use pytest instead"},
         {"Authorization": "Bearer key-1"}),
    ]


async def test_runner_steer_false_when_sandbox_has_no_active_turn(config, store, monkeypatch):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    _patch_http(monkeypatch, lambda url, body, headers:
                httpx.Response(200, json={"session_id": "t-steer", "accepted": False}))
    assert await runner.steer(_steerable_thread(store), "too late") is False


async def test_runner_steer_reports_missing_route_as_unsupported(config, store, monkeypatch):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    _patch_http(monkeypatch, lambda url, body, headers:
                httpx.Response(404, json={"detail": "Not Found"}))
    with pytest.raises(SteerUnsupported, match="does not support steering"):
        await runner.steer(_steerable_thread(store), "x")


async def test_runner_steer_reports_missing_session_as_unavailable(config, store, monkeypatch):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    _patch_http(monkeypatch, lambda url, body, headers:
                httpx.Response(404, json={"detail": {"code": "SESSION_NOT_FOUND", "error": "gone"}}))
    with pytest.raises(SteerUnavailable, match="session not found"):
        await runner.steer(_steerable_thread(store), "x")


async def test_runner_steer_requires_a_running_sandbox(config, store):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    store.create_thread(thread_id="t-nosbx", title="t", origin="web")
    with pytest.raises(SteerUnavailable, match="sandbox is not running"):
        await runner.steer(store.get_thread("t-nosbx"), "x")


async def test_runner_steer_400_is_a_value_error(config, store, monkeypatch):
    runner = AgentRunner(config, FakeProviderService(), store=store)
    _patch_http(monkeypatch, lambda url, body, headers:
                httpx.Response(400, json={"detail": {"error": "Steer message must not be empty"}}))
    with pytest.raises(ValueError, match="must not be empty"):
        await runner.steer(_steerable_thread(store), "x")


async def test_steer_publishes_inside_the_running_turn(service, store):
    svc = service
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-1"}
        started.set()
        await release.wait()
        yield {"type": "complete", "turn_id": "turn-1"}

    svc.runner.prompt = blocking_prompt
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "long task")
    await asyncio.wait_for(started.wait(), timeout=2)

    result = await svc.steer(thread["id"], "change course")
    assert result == {"ok": True, "accepted": True, "turn_id": "turn-1"}
    assert svc.runner.steer_calls == [(thread["id"], "change course")]

    release.set()
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    events = store.get_events(thread["id"])
    steered = [e for e in events if e["type"] == "user.steered"]
    assert len(steered) == 1
    assert steered[0]["turn_id"] == "turn-1"
    assert steered[0]["payload"] == {"content": "change course"}
    # The steer is not a second user turn.
    assert [e["type"] for e in events].count("user.message") == 1


async def test_steer_requires_an_active_turn(service, store):
    svc = service
    thread = svc.create_thread(title="t")
    with pytest.raises(NotSteerable, match="not running a turn"):
        await svc.steer(thread["id"], "x")
    assert svc.runner.steer_calls == []


async def test_steer_refused_when_the_sandbox_has_no_active_turn(service, store):
    svc = service
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-2"}
        started.set()
        await release.wait()
        yield {"type": "complete", "turn_id": "turn-2"}

    svc.runner.prompt = blocking_prompt
    svc.runner.steer_result = False
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "work")
    await asyncio.wait_for(started.wait(), timeout=2)

    with pytest.raises(NotSteerable, match="no active turn"):
        await svc.steer(thread["id"], "x")
    assert not [e for e in store.get_events(thread["id"]) if e["type"] == "user.steered"]

    release.set()
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)


def test_steer_endpoint_maps_outcomes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from ankaloop.memory import reset_memory_manager

    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    reset_memory_manager()
    from ankacloud.main import build_app

    client = TestClient(build_app())
    try:
        tid = client.post("/api/threads", json={"title": "steer"}).json()["id"]
        threads = client.app.state.threads

        async def ok(thread_id, text):
            assert text == "change course"
            return {"ok": True, "accepted": True, "turn_id": "turn-1"}

        monkeypatch.setattr(threads, "steer", ok)
        r = client.post(f"/api/threads/{tid}/steer", json={"content": " change course "})
        assert r.status_code == 200 and r.json()["accepted"] is True

        r = client.post(f"/api/threads/{tid}/steer", json={"content": "   "})
        assert r.status_code == 400

        async def busy(thread_id, text):
            raise NotSteerable("thread is not running a turn")

        monkeypatch.setattr(threads, "steer", busy)
        r = client.post(f"/api/threads/{tid}/steer", json={"content": "x"})
        assert r.status_code == 409

        async def old(thread_id, text):
            raise SteerUnsupported("sandbox ankaloop does not support steering")

        monkeypatch.setattr(threads, "steer", old)
        r = client.post(f"/api/threads/{tid}/steer", json={"content": "x"})
        assert r.status_code == 501

        async def down(thread_id, text):
            raise SteerUnavailable("sandbox unreachable")

        monkeypatch.setattr(threads, "steer", down)
        r = client.post(f"/api/threads/{tid}/steer", json={"content": "x"})
        assert r.status_code == 503

        # Home steers its in-process agent; idle has no active turn.
        r = client.post("/api/threads/home/steer", json={"content": "x"})
        assert r.status_code == 409
        async def home_ok(text):
            return {"ok": True, "accepted": True, "turn_id": "home-1"}
        monkeypatch.setattr(client.app.state.home, "steer", home_ok)
        r = client.post("/api/threads/home/steer", json={"content": "x"})
        assert r.status_code == 200 and r.json()["accepted"] is True
    finally:
        reset_memory_manager()
