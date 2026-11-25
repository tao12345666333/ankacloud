import asyncio
import json

from starlette.requests import Request

from ankacloud.events import EventBus
from ankacloud.store import Store
from ankacloud.web.routes import create_web_router


async def test_reconnect_does_not_skip_an_overtaken_terminal_event(tmp_path):
    """A terminal event must reach the live client before newer events."""
    store = Store(str(tmp_path / "events.db"))
    store.create_thread(thread_id="t-1", title="test", origin="web")
    bus = EventBus(store)
    router = create_web_router(
        type("Threads", (), {"store": store, "bus": bus, "get_thread": store.get_thread})(), None
    )
    route = next(r for r in router.routes if r.path == "/api/threads/{thread_id}/stream")

    terminal_persisted = asyncio.Event()
    release_terminal = asyncio.Event()
    newer_delivered = asyncio.Event()
    stream_ready = asyncio.Event()
    deliver = bus.deliver
    flush = bus.flush

    async def reordered_deliver(thread_id, event):
        if event["type"] == "assistant.message":
            terminal_persisted.set()
            await release_terminal.wait()
        await deliver(thread_id, event)
        if event["type"] == "thread.titled":
            newer_delivered.set()

    async def observed_flush(thread_id=None):
        await flush(thread_id)
        stream_ready.set()

    bus.deliver = reordered_deliver
    bus.flush = observed_flush
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": "/api/threads/t-1/stream",
        "raw_path": b"/api/threads/t-1/stream",
        "query_string": b"after_seq=0&types=assistant.message,thread.titled",
        "headers": [(b"host", b"testserver"), (b"last-event-id", b"0")],
        "client": ("testclient", 123), "server": ("testserver", 80),
    }
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request(scope, receive=receive)
    response = await route.endpoint("t-1", request)
    body = response.body_iterator
    first_frame = asyncio.create_task(anext(body))
    tasks = [first_frame]
    try:
        await asyncio.wait_for(stream_ready.wait(), timeout=1)
        terminal = asyncio.create_task(bus.publish(
            thread_id="t-1", turn_id="turn-1", type="assistant.message",
            payload={"content": "done"},
        ))
        tasks.append(terminal)
        await terminal_persisted.wait()
        newer = asyncio.create_task(bus.publish(
            thread_id="t-1", turn_id="turn-1", type="thread.titled",
            payload={"title": "finished"},
        ))
        tasks.append(newer)
        # The buggy publisher delivers the newer event while the terminal is
        # held. Its seq 2 then becomes Last-Event-ID, so a reconnect skips seq 1.
        try:
            await asyncio.wait_for(newer_delivered.wait(), timeout=0.1)
        except asyncio.TimeoutError:
            pass

        async def publish_and_read():
            release_terminal.set()
            await asyncio.gather(terminal, newer)
            frames = [await first_frame]
            first = json.loads(next(
                line.removeprefix("data: ") for line in frames[0].splitlines()
                if line.startswith("data: ")
            ))
            assert (first["seq"], first["type"]) == (1, "assistant.message")
            frames.append(await anext(body))
            replayed = [json.loads(line.removeprefix("data: "))
                        for frame in frames for line in frame.splitlines()
                        if line.startswith("data: ")]
            assert [(event["seq"], event["type"]) for event in replayed] == [
                (1, "assistant.message"), (2, "thread.titled"),
            ]

        await asyncio.wait_for(publish_and_read(), timeout=1)
        await asyncio.wait_for(body.aclose(), timeout=1)
    finally:
        release_terminal.set()
        first_frame.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await body.aclose()
        await bus.aclose()
        store.close()
