import asyncio
import contextlib
import time

import pytest

pytestmark = pytest.mark.asyncio


async def test_publish_fans_out_and_persists(store):
    from ankacloud.events import EventBus

    bus = EventBus(store)
    store.create_thread(thread_id="t-1", title="x", origin="web")
    q = await bus.subscribe("t-1")
    ev = await bus.publish(thread_id="t-1", turn_id=None, type="user.message", payload={"content": "hi"})
    got = await asyncio.wait_for(q.get(), timeout=1)
    assert got["seq"] == ev["seq"] == 1
    await bus.unsubscribe("t-1", q)
    # persisted for replay
    assert store.get_events("t-1")[0]["payload"]["content"] == "hi"


async def test_turn_lifecycle(service, store):
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "chunk", "content": "你好"},
        {"type": "chunk", "content": "，世界"},
        {"type": "tool", "tool_name": "bash", "event": "call_start"},
        {"type": "complete", "turn_id": "turn-1", "status": "completed"},
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "跑一下")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "idle"
    assert t["current_turn_id"] is None

    events = store.get_events(thread["id"])
    types = [e["type"] for e in events]
    assert types[0] == "user.message"
    assert "tool" in types and "turn.complete" in types
    # assistant message is the accumulated chunk text
    assert store.get_message(thread["id"], "turn-1", "assistant.message")["content"] == "你好，世界"
    # session backup attempted after the turn
    assert svc.runner.backups == [thread["id"]]


async def test_terminal_event_accepts_the_next_message(service, store):
    """A terminal event means the old task no longer owns the turn lock."""
    svc = service
    svc.runner.scripts.extend([
        [{"type": "start", "turn_id": "turn-1"},
         {"type": "chunk", "content": "one"},
         {"type": "complete", "turn_id": "turn-1", "status": "completed"}],
        [{"type": "start", "turn_id": "turn-2"},
         {"type": "chunk", "content": "two"},
         {"type": "complete", "turn_id": "turn-2", "status": "completed"}],
    ])
    backup_started = asyncio.Event()
    release_backup = asyncio.Event()

    async def backup(thread):
        svc.runner.backups.append(thread["id"])
        backup_started.set()
        await release_backup.wait()

    svc.runner.backup_session = backup
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "one")
    await asyncio.wait_for(backup_started.wait(), timeout=2)
    release_backup.set()
    # Replay is the same public completion signal used by the HTTP event API.
    while True:
        events = store.get_events(thread["id"])
        if any(e["type"] == "assistant.message" for e in events):
            break
        await asyncio.sleep(0)
    await asyncio.wait_for(svc.send(thread["id"], "two"), timeout=1)
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    assert [text for _thread, text in svc.runner.prompt_calls] == ["one", "two"]


async def test_error_frame_marks_error_state(service, store):
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-9"},
        {"type": "error", "turn_id": "turn-9", "error": "provider boom"},
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    assert store.get_thread(thread["id"])["agent_state"] == "error"
    assert store.get_message(thread["id"], "turn-9", "assistant.message") is None


async def test_error_frame_without_turn_id_is_tied_to_the_turn(service, store):
    """ankaloop's error frame carries no turn_id; the control plane must add
    the one it knows, or the terminal event belongs to no turn: the sweep
    would re-report it and Telegram would never finalize the turn."""
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-7"},
        {"type": "error", "error": "provider boom"},  # no turn_id
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert [e["turn_id"] for e in errors] == ["turn-7"]
    assert errors[0]["payload"]["turn_id"] == "turn-7"
    assert store.turn_terminal_type(thread["id"], "turn-7") == "turn.error"
    t = store.get_thread(thread["id"])
    assert (t["agent_state"], t["current_turn_id"]) == ("error", None)


async def test_stream_drop_before_any_turn_id_adopts_the_sandbox_turn(service, store):
    """A slow first model call can outlive the stream timeout, so the stream
    dies before any frame carried a turn id. The sandbox still runs the turn;
    its timeline names it, and the control plane must adopt that id instead of
    reporting a failure for work that is about to finish."""
    svc = service
    svc.runner.timeline_events = [
        {"id": "a", "type": "turn.start", "timestamp": "t1", "session_id": "x",
         "data": {"turn_id": "turn-late"}},
    ]
    svc.runner.recover_results = [{"status": "completed", "response": "finished anyway"}]

    async def prompt(thread, text):
        from ankaloop.client.exceptions import PromptError

        raise PromptError("Stream failed: peer closed connection")
        yield  # pragma: no cover

    svc.runner.prompt = prompt
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    assert svc.runner.recover_calls == ["turn-late"]
    events = store.get_events(thread["id"])
    assert [e["turn_id"] for e in events if e["type"] == "turn.complete"] == ["turn-late"]
    assert store.get_message(thread["id"], "turn-late", "assistant.message")["content"] == "finished anyway"
    t = store.get_thread(thread["id"])
    assert (t["agent_state"], t["current_turn_id"]) == ("idle", None)


async def test_stream_drop_without_any_turn_fails_with_a_terminal_event(service, store):
    """No turn id anywhere (the request died before the turn started): fail
    the turn with a terminal event that still names the thread's state, and
    leave no stale pointer for the sweep to chase."""
    svc = service
    svc.runner.timeline_events = []

    async def prompt(thread, text):
        from ankaloop.client.exceptions import PromptError

        raise PromptError("Stream failed: ")
        yield  # pragma: no cover

    svc.runner.prompt = prompt
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    assert svc.runner.recover_calls == []
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert len(errors) == 1 and errors[0]["turn_id"] is None
    t = store.get_thread(thread["id"])
    assert (t["agent_state"], t["current_turn_id"]) == ("error", None)


def _stream_drop_prompt(turn_id: str | None):
    """A prompt generator that dies with PromptError like a dropped stream."""
    from ankaloop.client.exceptions import PromptError

    async def prompt(thread, text):
        if turn_id:
            yield {"type": "start", "turn_id": turn_id}
        raise PromptError("Stream failed: ")  # str(httpx.ReadTimeout) is empty

    return prompt


async def test_recovered_terminal_event_accepts_the_next_message(service, store):
    """Recovered turns have the same terminal readiness contract."""
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-recovered")
    svc.runner.recover_results = [{"status": "completed", "response": "recovered"}]
    backup_started = asyncio.Event()
    release_backup = asyncio.Event()

    async def backup(thread):
        backup_started.set()
        await release_backup.wait()

    svc.runner.backup_session = backup
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "one")
    await asyncio.wait_for(backup_started.wait(), timeout=2)
    release_backup.set()
    while not any(e["type"] == "assistant.message" for e in store.get_events(thread["id"])):
        await asyncio.sleep(0)

    del svc.runner.prompt
    svc.runner.scripts.append([{"type": "start", "turn_id": "turn-next"},
                               {"type": "complete", "turn_id": "turn-next"}])
    await asyncio.wait_for(svc.send(thread["id"], "two"), timeout=1)
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    assert [text for _thread, text in svc.runner.prompt_calls] == ["two"]


async def test_stream_drop_recovers_completed_turn(service, store, monkeypatch):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-7")
    # first poll: still running, second poll: finished server-side
    svc.runner.recover_results = [
        {"status": "running"},
        {"status": "completed", "response": "恢复出来的最终回答"},
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "idle"
    assert t["current_turn_id"] is None
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.complete" in types and "turn.error" not in types
    assert store.get_message(thread["id"], "turn-7", "assistant.message")["content"] == "恢复出来的最终回答"
    # session backup still runs after recovery
    assert svc.runner.backups == [thread["id"]]


async def test_stream_drop_backfills_missing_tool_complete(service, store, monkeypatch):
    """A lost call_complete must not leave the tool call as "Running" forever."""
    import ankacloud.threads as threads_mod
    from ankaloop.client.exceptions import PromptError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service

    async def prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-7"}
        yield {"type": "chunk", "content": "pushing"}
        # the stream dies while the sandbox runs the tool: call_complete
        # never streams, but call_start did reach the control plane
        yield {"type": "tool", "event": "call_start", "tool_name": "bash",
               "tool_id": "call_1", "arguments": {"command": "git push"}}
        raise PromptError("Stream failed: ")

    svc.runner.prompt = prompt
    svc.runner.recover_results = [
        {"status": "running"},
        {"status": "completed", "response": "done"},
    ]
    svc.runner.timeline_events = [
        {"id": "a", "type": "tool.call_start", "timestamp": "t1", "session_id": "x",
         "data": {"turn_id": "turn-7", "tool_id": "call_1", "tool_name": "bash", "step": 3}},
        {"id": "b", "type": "tool.call_complete", "timestamp": "t2", "session_id": "x",
         "data": {"turn_id": "turn-7", "tool_id": "call_1", "tool_name": "bash",
                  "success": True, "duration_ms": 123.4, "result_length": 639}},
        # other turns / non-tool events must be ignored
        {"id": "c", "type": "tool.call_complete", "timestamp": "t3", "session_id": "x",
         "data": {"turn_id": "turn-other", "tool_id": "call_9", "tool_name": "bash", "success": True}},
        {"id": "d", "type": "turn.complete", "timestamp": "t4", "session_id": "x",
         "data": {"turn_id": "turn-7"}},
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    all_events = store.get_events(thread["id"])
    tool_events = [e for e in all_events if e["type"] == "tool"]
    starts = [e for e in tool_events if e["payload"].get("event") == "call_start"]
    completes = [e for e in tool_events if e["payload"].get("event") == "call_complete"]
    # the streamed call_start is kept once; the lost call_complete is backfilled
    assert len(starts) == 1 and starts[0]["payload"]["tool_id"] == "call_1"
    assert len(completes) == 1 and completes[0]["payload"]["tool_id"] == "call_1"
    assert completes[0]["payload"]["success"] is True
    assert completes[0]["payload"]["result_length"] == 639
    assert "call_9" not in {e["payload"].get("tool_id") for e in tool_events}
    # backfilled tool events land before the recovered terminal events so the
    # UI groups them into the same turn's tool block
    turn_complete = next(e for e in all_events if e["type"] == "turn.complete")
    assert completes[0]["seq"] < turn_complete["seq"]
    assert store.get_thread(thread["id"])["agent_state"] == "idle"


async def test_recovery_timeout_still_backfills_finished_tools(service, store, monkeypatch):
    """Even when the poll window expires, completed tool calls are backfilled."""
    import ankacloud.threads as threads_mod
    from ankaloop.client.exceptions import PromptError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    svc = service

    async def prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-6"}
        yield {"type": "tool", "event": "call_start", "tool_name": "bash",
               "tool_id": "call_2"}
        raise PromptError("Stream failed: ")

    svc.runner.prompt = prompt
    svc.runner.recover_results = []  # never reachable
    svc.runner.timeline_events = [
        {"id": "a", "type": "tool.call_complete", "timestamp": "t1", "session_id": "x",
         "data": {"turn_id": "turn-6", "tool_id": "call_2", "tool_name": "bash",
                  "success": False, "duration_ms": 50.0, "result_length": 0}},
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=5)

    completes = [e for e in store.get_events(thread["id"])
                 if e["type"] == "tool" and e["payload"].get("event") == "call_complete"]
    assert len(completes) == 1 and completes[0]["payload"]["success"] is False
    assert store.get_thread(thread["id"])["agent_state"] == "error"


async def test_stream_drop_turn_failed(service, store, monkeypatch):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-8")
    svc.runner.recover_results = [{
        "status": "failed",
        "error": None,
        "error_envelope": {"code": "PROVIDER_TIMEOUT", "message": "upstream died"},
    }]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    assert store.get_thread(thread["id"])["agent_state"] == "error"
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert errors[-1]["payload"]["error"] == "upstream died"


async def test_stream_drop_recovery_timeout(service, store, monkeypatch):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-6")
    # recover_turn always returns None (e.g. turn handle evicted)
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=5)

    assert store.get_thread(thread["id"])["agent_state"] == "error"
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert "did not finish" in errors[-1]["payload"]["error"]


async def test_recovery_auth_error_surfaces_immediately(service, store, monkeypatch):
    """A 401 from ensure_ready must fail the turn now, not hide for an hour."""
    import ankacloud.threads as threads_mod
    from ankaloop.client.exceptions import ServerError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-401")

    async def unauthorized(thread):
        raise ServerError("Invalid or missing API key", status_code=401)

    svc.runner.ensure_ready = unauthorized
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    task = svc._turn_tasks[thread["id"]]
    await asyncio.wait_for(task, timeout=2)

    assert task.exception() is None
    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert len(errors) == 1
    assert "Invalid or missing API key" in errors[-1]["payload"]["error"]
    assert svc.runner.recover_calls == ["turn-401"]


async def test_recovery_session_load_500_surfaces_immediately(service, store, monkeypatch):
    """A 500 session-load failure is not transient; fail fast with its message."""
    import ankacloud.threads as threads_mod
    from ankaloop.client.exceptions import ServerError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-session-load")
    message = "Could not load session t-x: Unterminated string starting at: line 1 column 1"

    async def broken_session(thread):
        raise ServerError(message, status_code=500)

    svc.runner.ensure_ready = broken_session
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    task = svc._turn_tasks[thread["id"]]
    await asyncio.wait_for(task, timeout=2)

    assert task.exception() is None
    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert len(errors) == 1
    assert errors[-1]["payload"]["error"] == message
    assert svc.runner.recover_calls == ["turn-session-load"]


async def test_recovery_http_401_reports_status_and_body(service, store, monkeypatch):
    import ankacloud.threads as threads_mod
    from ankacloud.runner import SandboxHTTPError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-get-401")
    svc.runner.recover_results = [
        SandboxHTTPError(401, '{"detail": "Invalid or missing API key"}')
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert "401" in errors[-1]["payload"]["error"]
    assert "Invalid or missing API key" in errors[-1]["payload"]["error"]
    assert svc.runner.recover_calls == ["turn-get-401"]


async def test_recovery_http_500_is_retried_then_recovers(service, store, monkeypatch):
    import ankacloud.threads as threads_mod
    from ankacloud.runner import SandboxHTTPError

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-get-500")
    svc.runner.recover_results = [
        SandboxHTTPError(500, '{"detail": "internal server error"}'),
        {"status": "completed", "response": "recovered after 500"},
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "idle" and t["current_turn_id"] is None
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.complete" in types and "turn.error" not in types
    assert svc.runner.recover_calls == ["turn-get-500", "turn-get-500"]
    msg = store.get_message(thread["id"], "turn-get-500", "assistant.message")
    assert msg["content"] == "recovered after 500"


async def test_recovery_transient_errors_retry_until_deadline_with_last_error(
    service, store, monkeypatch
):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    svc = service
    svc.runner.prompt = _stream_drop_prompt("turn-transient")
    svc.runner.recover_results = [
        ConnectionError("first blip"),
        ConnectionError("last connection refused"),
    ] + [None] * 100
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=5)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    assert len(svc.runner.recover_calls) > 2
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    error = errors[-1]["payload"]["error"]
    assert "did not finish" in error and "recovery window" in error
    assert "last connection refused" in error
    assert "first blip" not in error


async def test_recover_turn_http_error_includes_status_and_body(config, store, monkeypatch):
    import httpx

    import ankacloud.runner as runner_mod
    from ankacloud.runner import AgentRunner, SandboxHTTPError
    from conftest import FakeProviderService

    for status in (401, 500):
        store.create_thread(thread_id=f"t-get-{status}", title="t", origin="web")
        store.update_thread(f"t-get-{status}", sandbox_id="sbx-1", sandbox_state="running",
                            sandbox_api_key="key-1")
        thread = store.get_thread(f"t-get-{status}")
        runner = AgentRunner(config, FakeProviderService(), store=store)

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, headers=None):
                return httpx.Response(status, text='{"detail": "sandbox said no"}')

        monkeypatch.setattr(runner_mod.httpx, "AsyncClient", Client)
        with pytest.raises(SandboxHTTPError) as exc_info:
            await runner.recover_turn(thread, "turn-x", allow_create=False)
        err = exc_info.value
        assert err.status_code == status
        assert str(status) in str(err)
        assert "sandbox said no" in str(err)


async def test_recover_turn_allow_create_false_resolves_agent_url(
    config, store, monkeypatch
):
    """Sweep recovery may get a handle without agent_url (InstaBox/Luxor).

    The URL lives on the thread row; without restoring it the poll URL becomes
    ``None/api/v1/...`` and every sweep tick fails with UnsupportedProtocol.
    """
    import httpx

    import ankacloud.runner as runner_mod
    from ankacloud.runner import AgentRunner
    from conftest import FakeProvider, FakeProviderService

    seen_urls: list[str] = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            seen_urls.append(url)
            return httpx.Response(200, json={"status": "running"})

    monkeypatch.setattr(runner_mod.httpx, "AsyncClient", Client)

    provider = FakeProvider()
    provider.sandbox.agent_url = None
    runner = AgentRunner(config, FakeProviderService(provider), store=store)

    store.create_thread(thread_id="t-saved-url", title="t", origin="web")
    store.update_thread("t-saved-url", sandbox_id="sbx-1", sandbox_state="running",
                        sandbox_api_key="key-1", agent_url="https://saved.example")
    thread = store.get_thread("t-saved-url")
    assert await runner.recover_turn(thread, "turn-1", allow_create=False) == {"status": "running"}
    assert seen_urls[-1] == "https://saved.example/api/v1/sessions/t-saved-url/turns/turn-1"
    assert provider.sandbox.agent_url == "https://saved.example"

    # Without a recorded URL, expose the agent port and persist it on the row.
    provider.sandbox.agent_url = None
    store.create_thread(thread_id="t-no-url", title="t", origin="web")
    store.update_thread("t-no-url", sandbox_id="sbx-1", sandbox_state="running",
                        sandbox_api_key="key-1")
    thread = store.get_thread("t-no-url")
    assert await runner.recover_turn(thread, "turn-2", allow_create=False) == {"status": "running"}
    exposed = "https://8080-fake.example"
    assert seen_urls[-1] == f"{exposed}/api/v1/sessions/t-no-url/turns/turn-2"
    assert provider.sandbox.agent_url == exposed
    assert store.get_thread("t-no-url")["agent_url"] == exposed


async def test_stream_drop_before_turn_start_marks_error(service, store):
    svc = service
    svc.runner.prompt = _stream_drop_prompt(None)
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "hi")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    assert store.get_thread(thread["id"])["agent_state"] == "error"
    # nothing to poll, so recovery was never attempted
    assert svc.runner.recover_calls == []
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert errors[-1]["payload"]["error"] == "PromptError: Stream failed"


async def test_concurrent_send_rejected(service, store):
    svc = service
    thread = svc.create_thread(title="t")
    # a script that never finishes: hold the lock via a real turn task
    hold = asyncio.Event()
    real_prompt = svc.runner.prompt

    async def slow_prompt(thread, text):
        async for f in real_prompt(thread, text):
            yield f

    async def blocking_prompt(thread, text):
        await hold.wait()
        yield {"type": "complete"}
        return
        yield

    svc.runner.prompt = blocking_prompt
    await svc.send(thread["id"], "first")
    await asyncio.sleep(0.05)
    with pytest.raises(RuntimeError):
        await svc.send(thread["id"], "second")
    hold.set()
    await asyncio.sleep(0.05)


async def test_archive_kills_sandbox(service, store):
    svc = service
    thread = svc.create_thread(title="t")
    await svc.archive(thread["id"])
    t = store.get_thread(thread["id"])
    assert t["archived_at"] is not None
    assert t["sandbox_state"] == "killed"
    assert svc.runner.provider.sandbox.killed is True


class _CountingDreamer:
    def __init__(self):
        self.requests = 0

    def request_dream(self) -> None:
        self.requests += 1


async def test_archive_is_idempotent(service, store):
    """A second archive on an already-archived thread is a no-op: the web menu
    stays open across the first click, and re-running archive would back up the
    session again, kill a dead sandbox, publish a second thread.archived and
    wake the dreamer a second time."""
    svc = service
    dreamer = _CountingDreamer()
    svc.dreamer = dreamer
    thread = svc.create_thread(title="t")

    await svc.archive(thread["id"])
    archived_at = store.get_thread(thread["id"])["archived_at"]
    await svc.archive(thread["id"])

    archived_events = [e for e in store.get_events(thread["id"]) if e["type"] == "thread.archived"]
    assert len(archived_events) == 1
    assert svc.runner.backups == [thread["id"]]
    assert dreamer.requests == 1
    # The first archive's timestamp is kept, not overwritten.
    assert store.get_thread(thread["id"])["archived_at"] == archived_at


# -- interrupted-turn sweep (control-plane restart mid-turn) ---------------

def _orphan(store, turn_id, tid="t-orphan", *, sandbox_state="running",
            agent_state="running"):
    """Seed a thread that looks like it was running a turn at process death."""
    from ankacloud.store import now

    store.create_thread(thread_id=tid, title=tid, origin="web")
    store.update_thread(tid, sandbox_id="sbx-1", sandbox_state=sandbox_state,
                        agent_state=agent_state, current_turn_id=turn_id,
                        last_active_at=now() - 10)
    return tid


async def test_sweep_publishes_completed_turn(service, store):
    svc = service
    tid = _orphan(store, "turn-100")
    svc.runner.recover_results = [{"status": "completed", "response": "真正的最终回答"}]

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 1
    t = store.get_thread(tid)
    assert t["agent_state"] == "idle" and t["current_turn_id"] is None
    types = [e["type"] for e in store.get_events(tid)]
    assert "turn.complete" in types and "turn.error" not in types
    msg = store.get_message(tid, "turn-100", "assistant.message")
    assert msg["content"] == "真正的最终回答"
    assert svc.runner.backups == [tid]


async def test_sweep_skips_tracked_and_terminal_turns(service, store):
    svc = service
    tracked = _orphan(store, "turn-200", tid="t-tracked")
    svc._turn_tasks[tracked] = asyncio.create_task(asyncio.sleep(0))
    done = _orphan(store, "turn-201", tid="t-done")
    store.append_event(thread_id=done, turn_id="turn-201",
                       type="turn.cancelled", payload={})

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 0
    # neither turn was polled: one is locally tracked, one already terminal
    assert svc.runner.recover_calls == []
    assert store.get_thread(done)["current_turn_id"] is None
    assert store.get_thread(tracked)["current_turn_id"] == "turn-200"


async def test_sweep_errors_when_sandbox_gone(service, store):
    svc = service
    tid = _orphan(store, "turn-300", sandbox_state="killed")

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 1
    assert store.get_thread(tid)["agent_state"] == "error"
    assert store.get_thread(tid)["current_turn_id"] is None
    errors = [e for e in store.get_events(tid) if e["type"] == "turn.error"]
    assert "gone" in errors[-1]["payload"]["error"]
    assert svc.runner.recover_calls == []


async def test_sweep_leaves_fresh_running_turn_alone(service, store):
    svc = service
    tid = _orphan(store, "turn-400")
    svc.runner.recover_results = [{"status": "running"}]

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 0
    t = store.get_thread(tid)
    assert t["agent_state"] == "running" and t["current_turn_id"] == "turn-400"
    types = [e["type"] for e in store.get_events(tid)]
    assert "turn.complete" not in types and "turn.error" not in types


async def test_sweep_errors_after_recovery_window(service, store, monkeypatch):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    svc = service
    tid = _orphan(store, "turn-500")  # last_active_at is 10s in the past
    svc.runner.recover_results = [None]

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 1
    assert store.get_thread(tid)["agent_state"] == "error"
    errors = [e for e in store.get_events(tid) if e["type"] == "turn.error"]
    assert "did not finish" in errors[-1]["payload"]["error"]


async def test_sweep_continues_after_one_thread_raises(service, store):
    from ankacloud.runner import SandboxHTTPError
    from ankacloud.store import now

    svc = service
    good = _orphan(store, "turn-good", tid="t-good")
    bad = _orphan(store, "turn-bad", tid="t-bad")
    # list_threads is last_active_at DESC; make the failing thread come first.
    store.update_thread(bad, last_active_at=now())

    async def recover(thread, turn_id, *, allow_create=True):
        svc.runner.recover_calls.append(turn_id)
        if thread["id"] == bad:
            raise SandboxHTTPError(401, "bad credentials")
        return {"status": "completed", "response": "recovered after bad"}

    svc.runner.recover_turn = recover

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 2
    assert svc.runner.recover_calls[0] == "turn-bad"
    bad_thread = store.get_thread(bad)
    assert bad_thread["agent_state"] == "error" and bad_thread["current_turn_id"] is None
    bad_errors = [e for e in store.get_events(bad) if e["type"] == "turn.error"]
    assert "bad credentials" in bad_errors[-1]["payload"]["error"]
    good_thread = store.get_thread(good)
    assert good_thread["agent_state"] == "idle" and good_thread["current_turn_id"] is None
    msg = store.get_message(good, "turn-good", "assistant.message")
    assert msg["content"] == "recovered after bad"


async def test_sweep_transient_error_past_deadline_reports_real_error(
    service, store, monkeypatch
):
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    svc = service
    tid = _orphan(store, "turn-700")  # last_active_at is 10s in the past
    svc.runner.recover_results = [ConnectionError("connection refused")]

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 1
    t = store.get_thread(tid)
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    errors = [e for e in store.get_events(tid) if e["type"] == "turn.error"]
    assert "connection refused" in errors[-1]["payload"]["error"]


async def test_sweep_transient_error_before_deadline_keeps_running(service, store):
    svc = service
    tid = _orphan(store, "turn-701")
    svc.runner.recover_results = [ConnectionError("temporary blip")]

    recovered = await svc.sweep_interrupted_turns()

    assert recovered == 0
    t = store.get_thread(tid)
    assert t["agent_state"] == "running" and t["current_turn_id"] == "turn-701"
    types = [e["type"] for e in store.get_events(tid)]
    assert "turn.error" not in types


# -- cancelled task surfaces the sandbox's real outcome --------------------

async def test_cancelled_task_surfaces_completed_turn(service, store):
    svc = service
    # The sandbox already finished when the task gets cancelled: the handler
    # must publish the real result, not a bare "(cancelled)".
    hold = asyncio.Event()

    async def slow_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-600"}
        await hold.wait()
        yield {"type": "chunk", "content": "working"}

    svc.runner.prompt = slow_prompt
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.sleep(0.05)
    svc.runner.recover_results = [{"status": "completed", "response": "其实完成了"}]
    await svc.cancel(thread["id"])
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "idle" and t["current_turn_id"] is None
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.complete" in types and "turn.cancelled" not in types
    msg = store.get_message(thread["id"], "turn-600", "assistant.message")
    assert msg["content"] == "其实完成了"


async def test_cancelled_task_publishes_cancelled_when_still_running(service, store):
    svc = service
    # Sandbox says the turn is still running: keep the classic "(cancelled)"
    # note; the sweep will surface the real outcome on a later tick.
    hold = asyncio.Event()

    async def slow_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-700"}
        await hold.wait()
        yield {"type": "chunk", "content": "working"}

    svc.runner.prompt = slow_prompt
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.sleep(0.05)
    svc.runner.recover_results = [{"status": "running"}]
    await svc.cancel(thread["id"])
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.cancelled" in types and "turn.complete" not in types
    assert store.get_thread(thread["id"])["agent_state"] == "idle"

# -- stall watchdog: a silent stream must never leave the thread busy -------

async def test_stalled_stream_is_recovered_when_turn_finished(service, store):
    """The sandbox's frames stop arriving (no ping either): poll the turn and
    surface its real outcome instead of hanging in `running` forever."""
    svc = service
    svc.config.turn_stall_seconds = 0.05
    svc.config.turn_stall_recover_seconds = 0.05

    async def silent_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-800"}
        yield {"type": "chunk", "content": "看完了 104 个测试"}
        await asyncio.sleep(10)  # never yields again
        yield {"type": "complete", "turn_id": "turn-800"}

    svc.runner.prompt = silent_prompt
    svc.runner.recover_results = [{"status": "completed", "response": "review 结论：可以合并"}]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "review 一下")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=3)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "idle" and t["current_turn_id"] is None
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.complete" in types and "turn.error" not in types
    assert store.get_message(thread["id"], "turn-800", "assistant.message")["content"] == "review 结论：可以合并"
    assert svc.runner.recover_calls == ["turn-800"]


async def test_stalled_stream_without_terminal_turn_fails_and_frees_thread(service, store):
    """A stalled turn the sandbox never settles still gets a terminal event and
    releases the busy lock, so the user can send a new message."""
    svc = service
    svc.config.turn_stall_seconds = 0.05
    svc.config.turn_stall_recover_seconds = 0.05

    async def silent_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-801"}
        await asyncio.sleep(10)
        yield {"type": "complete"}

    svc.runner.prompt = silent_prompt
    svc.runner.recover_results = [{"status": "running"}]  # never terminal
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "review 一下")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=3)

    t = store.get_thread(thread["id"])
    assert t["agent_state"] == "error" and t["current_turn_id"] is None
    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert "recovery window" in errors[-1]["payload"]["error"]

    # The lock is free: a follow-up message is accepted again.
    del svc.runner.prompt  # back to the scripted FakeRunner.prompt
    svc.runner.scripts.append([{"type": "start", "turn_id": "turn-802"},
                               {"type": "complete", "turn_id": "turn-802"}])
    await svc.send(thread["id"], "再来一次")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=3)
    assert store.get_thread(thread["id"])["agent_state"] == "idle"


async def test_turn_timeout_before_the_first_frame_is_reported_as_itself(service, store):
    """A TimeoutError from inside the turn is that failure, not a stall.

    The sandbox health check raises TimeoutError when nothing answers on the
    agent port (a provider whose template was said to start `anka serve` but
    does not). The stall watchdog must not claim its own 1800s window expired
    two minutes in, which hid the real reason from the user.
    """
    svc = service
    svc.config.turn_stall_seconds = 30

    async def never_healthy(thread, text):
        raise TimeoutError("anka serve not healthy after 120s: exit=7")
        yield  # pragma: no cover — a generator that never yields

    svc.runner.prompt = never_healthy
    thread = svc.create_thread(title="t")
    started = time.monotonic()
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=3)

    errors = [e for e in store.get_events(thread["id"]) if e["type"] == "turn.error"]
    assert errors[-1]["payload"]["error"] == "anka serve not healthy after 120s: exit=7"
    assert time.monotonic() - started < 30  # the 30s stall window never elapsed
    assert store.get_thread(thread["id"])["agent_state"] == "error"


async def test_stall_watchdog_can_be_disabled(service, store):
    """turn_stall_seconds = 0 keeps the old unbounded behaviour."""
    import ankacloud.threads as threads_mod

    svc = service
    svc.config.turn_stall_seconds = 0
    agen = _agen_of([{"type": "chunk", "content": "a"}, {"type": "chunk", "content": "b"}])
    frames = [f async for f in threads_mod._iter_frames(agen, 0)]
    assert [f["content"] for f in frames] == ["a", "b"]


async def test_iter_frames_closes_the_underlying_stream_on_stall(service):
    """A stalled stream is closed, not leaked."""
    import ankacloud.threads as threads_mod

    closed = []

    async def agen():
        try:
            yield {"type": "chunk", "content": "a"}
            await asyncio.sleep(10)
        finally:
            closed.append(True)

    gen = agen()
    with pytest.raises(threads_mod._TurnStalled):
        async for _frame in threads_mod._iter_frames(gen, 0.05):
            pass
    assert closed == [True]


async def _agen_of(frames):
    for frame in frames:
        yield frame







async def test_publish_delivers_to_a_subscriber_registered_mid_publish(store):
    """A subscriber registered while a publish is writing still gets the event.

    The SSE stream subscribes before it replays its backlog, so a subscriber
    added while an event is being written must find that event in the queue
    (or in the backlog it reads afterwards) — never in neither.
    """
    from ankacloud.events import EventBus

    bus = EventBus(store)
    store.create_thread(thread_id="t-1", title="x", origin="web")
    original_append = store.append_event

    def slow_append_event(*args, **kwargs):
        # Hold the write open long enough for the subscriber to register.
        time.sleep(0.2)
        return original_append(*args, **kwargs)

    store.append_event = slow_append_event
    try:
        publish = asyncio.create_task(
            bus.publish(thread_id="t-1", turn_id=None, type="tool", payload={"tool_name": "bash"})
        )
        await asyncio.sleep(0.05)  # publish is inside the write now
        queue = await asyncio.wait_for(bus.subscribe("t-1"), timeout=1)
        event = await asyncio.wait_for(publish, timeout=1)
    finally:
        store.append_event = original_append
    got = await asyncio.wait_for(queue.get(), timeout=1)
    assert got["seq"] == event["seq"] == 1
    await bus.unsubscribe("t-1", queue)


# -- stream failures: overflow must not kill a running turn -----------------

async def test_overflow_frame_does_not_fail_the_turn(service, store, monkeypatch):
    """A dropped subscription (the sandbox could not keep up with our consumer)
    is lost observation, not a failed turn: no turn.error, no error state, and
    the real outcome is polled out of the sandbox."""
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service

    async def prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-of"}
        yield {"type": "chunk", "content": "partial "}
        yield {"type": "error", "error": "Turn stream consumer is too slow",
               "code": "SLOW_CONSUMER", "retryable": True}

    svc.runner.prompt = prompt
    svc.runner.recover_results = [{"status": "completed", "response": "做完了"}]
    thread = svc.create_thread(title="t")
    queue = await svc.bus.subscribe(thread["id"])
    await svc.send(thread["id"], "长任务")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=3)
    live = []
    while not queue.empty():
        live.append(queue.get_nowait())
    await svc.bus.unsubscribe(thread["id"], queue)

    events = store.get_events(thread["id"])
    types = [e["type"] for e in events]
    assert "turn.error" not in types
    assert "turn.complete" in types
    # the overflow was surfaced once, as a live-only non-terminal note (never
    # stored: the terminal event supersedes it)
    notes = [e for e in live if e["type"] == "turn.recovering"]
    assert len(notes) == 1
    assert notes[0]["payload"]["retryable"] is True
    assert notes[0]["payload"]["code"] == threads_mod.ERROR_STREAM_OVERFLOW
    assert "turn.recovering" not in types
    # recovery actually ran, and the turn ended well
    assert svc.runner.recover_calls == ["turn-of"]
    assert store.get_message(thread["id"], "turn-of", "assistant.message")["content"] == "做完了"
    assert store.get_thread(thread["id"])["agent_state"] == "idle"


async def test_overflow_allows_an_hour_long_turn(service, store, monkeypatch):
    """A turn that outlives four minutes of slow consumption still finishes.

    The poll window is the long-turn bound (an hour), not the stall watchdog;
    here the sandbox reports the turn running a few times before completing,
    which is what a 60-minute turn looks like from the control plane.
    """
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service
    assert threads_mod.RECOVER_TIMEOUT_SECONDS >= 3600

    async def prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-long"}
        yield {"type": "error", "error": "Turn stream consumer is too slow",
               "code": "SLOW_CONSUMER", "retryable": True}

    svc.runner.prompt = prompt
    # ~a 4-minute turn: many non-terminal polls before the answer exists.
    svc.runner.recover_results = [{"status": "running"}] * 240 + [
        {"status": "completed", "response": "跑了一小时也没被杀"},
    ]
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "跑久一点")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=10)

    assert store.get_thread(thread["id"])["agent_state"] == "idle"
    assert [e["type"] for e in store.get_events(thread["id"]) if e["type"] == "turn.error"] == []
    assert store.get_message(thread["id"], "turn-long", "assistant.message")["content"] == "跑了一小时也没被杀"


async def test_overflow_and_stall_use_different_codes(service, store, monkeypatch):
    """Overflow (too many frames) and stall (no frames) are opposite failures;
    their terminal reports must be distinguishable, and a stall must name the
    window that actually expired."""
    import ankacloud.threads as threads_mod

    monkeypatch.setattr(threads_mod, "RECOVER_POLL_SECONDS", 0.01)
    svc = service

    async def overflowing(thread, text):
        yield {"type": "start", "turn_id": "turn-code-1"}
        yield {"type": "error", "error": "Turn stream consumer is too slow",
               "code": "SLOW_CONSUMER", "retryable": True}

    svc.runner.prompt = overflowing
    svc.runner.recover_results = []  # never terminal -> the poll window expires
    monkeypatch.setattr(threads_mod, "RECOVER_TIMEOUT_SECONDS", 0.05)
    first = svc.create_thread(title="overflow")
    await svc.send(first["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[first["id"]], timeout=5)

    overflow_errors = [e for e in store.get_events(first["id"]) if e["type"] == "turn.error"]
    assert overflow_errors[-1]["payload"]["code"] == threads_mod.ERROR_STREAM_OVERFLOW
    assert "recovery window" in overflow_errors[-1]["payload"]["error"]

    svc.config.turn_stall_seconds = 0.05
    svc.config.turn_stall_recover_seconds = 0.05

    async def silent(thread, text):
        yield {"type": "start", "turn_id": "turn-code-2"}
        await asyncio.sleep(10)
        yield {"type": "complete", "turn_id": "turn-code-2"}

    svc.runner.prompt = silent
    svc.runner.recover_results = []
    second = svc.create_thread(title="stall")
    await svc.send(second["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[second["id"]], timeout=5)

    stall_errors = [e for e in store.get_events(second["id"]) if e["type"] == "turn.error"]
    assert stall_errors[-1]["payload"]["code"] == threads_mod.ERROR_STREAM_STALLED
    assert stall_errors[-1]["payload"]["code"] != overflow_errors[-1]["payload"]["code"]


async def test_stall_message_reports_the_window_and_the_elapsed_time(service, store):
    """The stall message must be self-evident: which window expired, and how
    long the stream had actually been open."""
    import ankacloud.threads as threads_mod

    async def agen():
        yield {"type": "chunk", "content": "a"}
        await asyncio.sleep(10)

    gen = agen()
    started = time.monotonic()
    with pytest.raises(threads_mod._TurnStalled) as caught:
        async for _frame in threads_mod._iter_frames(gen, 0.05):
            pass
    text = str(caught.value)
    assert "no frame for" in text and "stream open" in text
    # the elapsed figure is the real one, not the (much larger) stall window
    elapsed = time.monotonic() - started
    assert f"stream open {int(elapsed)}s" in text or f"stream open {int(elapsed) - 1}s" in text
    assert "1800" not in text


async def test_chunks_are_not_persisted_but_still_reach_subscribers(store):
    """Chunks are pure write amplification: history never replays them. They
    must still stream to subscribers, with a strictly increasing seq that does
    not collide with the events that are stored."""
    from ankacloud.events import EventBus

    bus = EventBus(store)
    store.create_thread(thread_id="t-live", title="x", origin="web")
    queue = await bus.subscribe("t-live")
    try:
        first = await bus.publish(thread_id="t-live", turn_id="t1", type="tool", payload={"tool_name": "bash"})
        chunks = [
            await bus.publish(thread_id="t-live", turn_id="t1", type="chunk", payload={"content": c})
            for c in ("a", "b", "c")
        ]
        last = await bus.publish(thread_id="t-live", turn_id="t1", type="turn.complete", payload={})
        received = [await asyncio.wait_for(queue.get(), timeout=1) for _ in range(5)]
    finally:
        await bus.unsubscribe("t-live", queue)

    # nothing chunk-shaped reached the store
    stored = store.get_events("t-live")
    assert [e["type"] for e in stored] == ["tool", "turn.complete"]
    # but every chunk reached the live subscriber, in order
    assert [e["payload"].get("content") for e in received if e["type"] == "chunk"] == ["a", "b", "c"]
    seqs = [e["seq"] for e in received]
    assert seqs == sorted(set(seqs)), seqs  # strictly increasing, no collisions
    assert first["seq"] < chunks[0]["seq"] < chunks[-1]["seq"] < last["seq"]
    # the persisted rows kept the numbers the bus handed to the subscribers
    assert [e["seq"] for e in stored] == [first["seq"], last["seq"]]


async def test_slow_but_steady_frames_are_not_a_stall(service, store):
    """Frames arriving slowly keep the turn alive: the watchdog measures the
    gap between frames, not the total turn length. Here every frame is well
    inside the window while the whole turn runs far past it."""
    svc = service
    svc.config.turn_stall_seconds = 0.05  # 50ms window

    async def slow_prompt(thread, text):
        yield {"type": "start", "turn_id": "turn-slow"}
        for i in range(20):  # 20 x 20ms = 400ms, 8x the stall window
            await asyncio.sleep(0.02)
            yield {"type": "chunk", "content": f"{i} "}
        yield {"type": "complete", "turn_id": "turn-slow"}

    svc.runner.prompt = slow_prompt
    thread = svc.create_thread(title="t")
    started = time.monotonic()
    await svc.send(thread["id"], "慢一点")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=5)

    assert time.monotonic() - started > 0.3  # the turn really outlived the window
    assert svc.runner.recover_calls == []  # never mistaken for a stall
    types = [e["type"] for e in store.get_events(thread["id"])]
    assert "turn.complete" in types and "turn.error" not in types
    assert store.get_thread(thread["id"])["agent_state"] == "idle"
    answer = store.get_message(thread["id"], "turn-slow", "assistant.message")["content"]
    assert answer.startswith("0 1 ") and answer.endswith("19 ")


async def test_create_thread_stores_provider_and_effort(service, store):
    p = store.create_provider(name="fast", api_type="openai", base_url="https://gw.example/v1",
                              api_key="", is_default=False, provider_id="pv-fast",
                              models=[{"model": "zai/glm-5.3-flash", "is_default": True}])
    mid = p["models"][0]["id"]
    thread = service.create_thread(title="t", model_id=mid, effort=" High ")
    row = store.get_thread(thread["id"])
    assert (row["llm_model_id"], row["llm_effort"]) == (mid, "high")
    # The public shape carries them too (thread list / detail).
    assert (thread["llm_model_id"], thread["llm_effort"]) == (mid, "high")

    # Empty values mean "use the resolved provider": no columns stored.
    plain = service.create_thread(title="t", model_id="", effort="")
    row = store.get_thread(plain["id"])
    assert (row["llm_model_id"], row["llm_effort"]) == (None, None)

    # A model the control plane does not know is a 400, not a silent default.
    with pytest.raises(ValueError, match="unknown model"):
        service.create_thread(title="t", model_id="pvm-missing")


async def test_create_thread_rejects_a_bad_effort(service):
    with pytest.raises(ValueError, match="unsupported effort"):
        service.create_thread(title="t", effort="extreme")


async def test_speed_metrics_measured_per_response(service, store):
    """Every streamed answer segment is timed: TTFT and estimated tok/s."""
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-sp"},
        {"type": "chunk", "content": "a" * 300},
        {"type": "tool", "tool_name": "bash", "event": "call_start"},
        {"type": "tool", "tool_name": "bash", "event": "call_complete", "success": True},
        {"type": "chunk", "content": "b" * 300},
        {"type": "complete", "turn_id": "turn-sp", "status": "completed"},
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    msg = store.get_message(thread["id"], "turn-sp", "assistant.message")
    speed = msg["speed"]
    # Two responses: before the tool call and after it.
    assert len(speed) == 2
    for seg in speed:
        assert seg["chars"] == 300
        assert seg["tokens"] == 100          # 300 chars / CHARS_PER_TOKEN(3)
        assert seg["tokens_per_second"] > 0
        assert seg["ttft_ms"] >= 0
    assert msg["content"] == "a" * 300 + "b" * 300


async def test_speed_metrics_absent_when_nothing_streamed(service, store):
    """No chunks (e.g. a tool-only turn) means no speed field to render."""
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-ns"},
        {"type": "complete", "turn_id": "turn-ns", "status": "completed"},
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "go")
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    msg = store.get_message(thread["id"], "turn-ns", "assistant.message")
    assert msg is not None and "speed" not in msg


async def test_speed_tracker_reasoning_does_not_reset_ttft():
    """Reasoning frames belong to the same response wait; TTFT spans them."""
    from ankacloud.threads import _SpeedTracker

    class Clock:
        def __init__(self):
            self.t = 1.0

        def time(self):
            return self.t

    tracker = _SpeedTracker()
    clock = Clock()
    tracker._loop = clock
    tracker._mark = 0.0
    tracker.on_frame({"type": "reasoning", "content": "think"})
    clock.t = 3.0
    tracker.on_frame({"type": "chunk", "content": "hi"})
    clock.t = 4.0
    tracker.on_frame({"type": "chunk", "content": " there"})
    seg, = tracker.metrics()
    assert seg["ttft_ms"] == 3000
    assert seg["chars"] == 8


async def test_speed_tracker_ttft_covers_the_wait_not_the_gap():
    """TTFT runs from the request to the first token; the rate excludes it."""
    from ankacloud.threads import _SpeedTracker

    tracker = _SpeedTracker()
    assert tracker.metrics() is None
    tracker.on_frame({"type": "chunk", "content": "x" * 30})
    tracker.on_frame({"type": "chunk", "content": "y" * 30})
    seg, = tracker.metrics()
    assert seg["chars"] == 60 and seg["tokens"] == 20
    # TTFT starts at tracker construction, so it is positive here; the rate is
    # over the streaming span only and therefore unbounded above by TTFT.
    assert seg["ttft_ms"] >= 0
