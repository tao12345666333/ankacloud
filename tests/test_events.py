"""EventBus: which frames are stored, when they are stored, and in what order."""

import asyncio


async def _publish(bus, type_, content, *, turn_id="turn-1", thread_id="t-1"):
    return await bus.publish(
        thread_id=thread_id, turn_id=turn_id, type=type_,
        payload={"type": type_, "turn_id": turn_id, "content": content},
    )


async def test_reasoning_fragments_are_relayed_and_stored_once(store):
    """Every fragment reaches subscribers; the row is written at the barrier."""
    from ankacloud.events import EventBus

    store.create_thread(thread_id="t-1", title="x", origin="web")
    bus = EventBus(store)
    queue = await bus.subscribe("t-1")

    first = await _publish(bus, "reasoning", "Think")
    for word in ("ing", " about", " it"):
        await _publish(bus, "reasoning", word)

    frames = [queue.get_nowait() for _ in range(4)]
    assert "".join(frame["payload"]["content"] for frame in frames) == "Thinking about it"
    # A frame costs no commit: nothing is in history until the span is written.
    assert store.get_events("t-1") == []

    await _publish(bus, "assistant.message", "hi")
    rows = store.get_events("t-1")
    assert [row["type"] for row in rows] == ["reasoning", "assistant.message"]
    # The row stands for the span, so it keeps the span's first seq; the numbers
    # the fragments took are simply unused.
    assert rows[0]["seq"] == first["seq"]
    assert rows[0]["payload"] == {"content": "Thinking about it", "fragments": 4}
    await bus.aclose()


async def test_a_full_span_is_written_before_any_later_event(store, monkeypatch):
    """Size, not just a barrier, ends a span: memory stays bounded."""
    from ankacloud import events as events_module
    from ankacloud.events import EventBus

    monkeypatch.setattr(events_module, "SPAN_BYTES", 16)
    store.create_thread(thread_id="t-1", title="x", origin="web")
    bus = EventBus(store)

    await _publish(bus, "reasoning", "0123456789")
    assert store.get_events("t-1") == []
    await _publish(bus, "reasoning", "abcdefghij")

    rows = store.get_events("t-1")
    assert [row["payload"] for row in rows] == [
        {"content": "0123456789abcdefghij", "fragments": 2}
    ]
    await bus.aclose()


async def test_a_span_that_stays_open_is_written_by_the_flusher(store, monkeypatch):
    """A slow stream is in history too, without waiting for the turn to end."""
    from ankacloud import events as events_module
    from ankacloud.events import EventBus

    monkeypatch.setattr(events_module, "SPAN_SECONDS", 0.01)
    store.create_thread(thread_id="t-1", title="x", origin="web")
    bus = EventBus(store)

    await _publish(bus, "reasoning", "thinking out loud")
    for _ in range(100):
        if store.get_events("t-1"):
            break
        await asyncio.sleep(0.01)

    rows = store.get_events("t-1")
    assert [(row["type"], row["payload"]["content"]) for row in rows] == [
        ("reasoning", "thinking out loud")
    ]
    await bus.aclose()


async def test_stored_events_never_overtake_the_text_before_them(store):
    """reasoning, a tool call, then more reasoning: history keeps that order."""
    from ankacloud.events import EventBus

    store.create_thread(thread_id="t-1", title="x", origin="web")
    bus = EventBus(store)

    await _publish(bus, "reasoning", "first I look")
    await _publish(bus, "tool", "bash")
    await _publish(bus, "reasoning", "then I answer")
    await _publish(bus, "assistant.message", "done")

    rows = store.get_events("t-1")
    assert [row["type"] for row in rows] == [
        "reasoning", "tool", "reasoning", "assistant.message"
    ]
    assert [row["payload"]["content"] for row in rows if row["type"] == "reasoning"] == [
        "first I look", "then I answer"
    ]
    seqs = [row["seq"] for row in rows]
    assert seqs == sorted(set(seqs))
    await bus.aclose()


async def test_close_writes_what_is_still_buffered(store):
    """A shutdown is not allowed to lose the text the user is reading."""
    from ankacloud.events import EventBus

    store.create_thread(thread_id="t-1", title="x", origin="web")
    bus = EventBus(store)

    await _publish(bus, "reasoning", "half a thought")
    await bus.aclose()

    assert [row["payload"]["content"] for row in store.get_events("t-1")] == ["half a thought"]
