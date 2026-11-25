"""EventBus: fan a turn's frames out live, and store its deltas once per span.

A turn streams one frame per token fragment, and #113 showed what a commit per
frame costs: publishing is the control plane's read path on the sandbox's relay,
so a producer that cannot keep up overflows the relay's per-turn queue, which
drops the subscriber and turns a running turn into a failed one.

``chunk`` frames are never stored (the turn's ``assistant.message`` carries the
whole answer). ``reasoning`` is the same write amplification one class over: one
row per fragment, and history only ever reads the text the user saw. It is
therefore buffered into a span and written once — when the span fills, when it
has been open for :data:`SPAN_SECONDS`, or when the thread publishes a stored
event that must not overtake it. A frame costs a list append; the commit happens
off the frame path.
"""

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .store import Store, now

logger = logging.getLogger("ankacloud.events")

# Live-only types: relayed to subscribers, never written to ``events``.
#
# * ``chunk``: one row per streamed token fragment, and history never reads
#   them back (the turn's assistant.message carries the whole answer). Persisting
#   them was pure write amplification: a commit per token, and a producer that
#   outran that commit rate overflowed the sandbox's 256-entry per-turn stream
#   queue, which dropped the subscriber and turned a running turn into a failed
#   one.
# * ``turn.recovering``: a transient "the event stream was interrupted, the turn
#   is still being polled" note. The real terminal event supersedes it, so
#   replaying it from history would only add noise.
LIVE_ONLY_TYPES = frozenset({"chunk", "turn.recovering"})

# Coalesced types: relayed fragment by fragment, stored as one row per span.
COALESCED_TYPES = frozenset({"reasoning"})

# A span is written when it reaches this many bytes ...
SPAN_BYTES = 4096
# ... or when it has been open this long, so a long stream is never only in
# memory ...
SPAN_SECONDS = 0.25
# ... or when the thread publishes a stored event (the ordering barrier below).


@dataclass
class _Span:
    """The fragments of one coalesced stream, waiting for their single row."""

    thread_id: str
    turn_id: str | None
    type: str
    seq: int
    started: float
    parts: list[str] = field(default_factory=list)
    size: int = 0

    def row(self) -> dict:
        # The row keeps the span's *first* seq: the numbers in between are
        # simply unused, which readers already tolerate for live-only chunks.
        return {
            "thread_id": self.thread_id, "turn_id": self.turn_id,
            "seq": self.seq, "type": self.type,
            "payload": {"content": "".join(self.parts), "fragments": len(self.parts)},
            "created_at": now(),
        }


def _fragment_text(payload: dict) -> str:
    content = payload.get("content")
    return content if isinstance(content, str) else ""


class EventBus:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._seq_lock = asyncio.Lock()
        # thread -> last seq handed out, live-only events included. Enforced in
        # one place so a chunk and a persisted event can never share a number:
        # subscribers drop anything at or below the last seq they drew.
        self._live_seq: dict[str, int] = {}
        # (thread, turn, type) -> the open span of that delta stream.
        self._spans: dict[tuple[str, str | None, str], _Span] = {}
        self._flusher: asyncio.Task | None = None

    async def _reserve_seq(self, thread_id: str) -> int:
        """Next seq for this thread. Caller holds ``_seq_lock``."""
        seq = self._live_seq.get(thread_id)
        if seq is None:
            # First event since start-up: seed above whatever is stored so the
            # numbering stays monotonic across a restart.
            seq = await asyncio.to_thread(self.store.max_event_seq, thread_id)
        seq += 1
        self._live_seq[thread_id] = seq
        return seq

    async def publish(self, *, thread_id: str, turn_id: str | None, type: str, payload: dict) -> dict:
        # Reserve, account for and deliver the event under one lock: a later
        # event must not reach a subscriber first and move its reconnect cursor
        # past the event with the lower number.
        async with self._seq_lock:
            seq = await self._reserve_seq(thread_id)
            event = {
                "thread_id": thread_id, "turn_id": turn_id,
                "seq": seq, "type": type, "payload": payload, "created_at": now(),
            }
            if type in COALESCED_TYPES:
                await self._add_fragment(event)
            elif type not in LIVE_ONLY_TYPES:
                # Ordering barrier: a stored event must never overtake the text
                # published before it, or a reader replaying history sees the
                # answer above the reasoning it followed.
                await self._flush_spans(thread_id)
                event = await asyncio.to_thread(
                    self.store.append_event, thread_id=thread_id, turn_id=turn_id,
                    type=type, payload=payload, seq=seq,
                )
                # The store is authoritative (it also wins against rows written
                # around the bus); keep the counter at or above it.
                self._live_seq[thread_id] = max(seq, event["seq"])
            await self.deliver(thread_id, event)
        return event

    async def _add_fragment(self, event: dict) -> None:
        """Add one delta fragment to its span; write the span when it is full."""
        key = (event["thread_id"], event["turn_id"], event["type"])
        span = self._spans.get(key)
        if span is None:
            span = _Span(
                thread_id=event["thread_id"], turn_id=event["turn_id"],
                type=event["type"], seq=event["seq"], started=time.monotonic(),
            )
            self._spans[key] = span
            self._ensure_flusher()
        text = _fragment_text(event["payload"])
        span.parts.append(text)
        span.size += len(text.encode())
        if span.size >= SPAN_BYTES:
            self._spans.pop(key, None)
            await self._write([span])

    async def _flush_spans(self, thread_id: str | None = None) -> None:
        """Write the open spans of one thread (or of every thread)."""
        keys = [k for k in self._spans if thread_id is None or k[0] == thread_id]
        spans = [self._spans.pop(key) for key in keys]
        if spans:
            await self._write(spans)

    async def _write(self, spans: list[_Span]) -> None:
        try:
            await asyncio.to_thread(
                self.store.append_events, [span.row() for span in spans]
            )
        except Exception:  # noqa: BLE001 — history must never fail a turn
            logger.exception("failed to persist %d coalesced event(s)", len(spans))

    async def flush(self, thread_id: str | None = None) -> None:
        """Write what this thread has buffered, so a replay from the store sees it."""
        async with self._seq_lock:
            await self._flush_spans(thread_id)

    def _ensure_flusher(self) -> None:
        if self._flusher is not None and not self._flusher.done():
            return
        self._flusher = asyncio.create_task(self._flush_forever(), name="event-flusher")

    async def _flush_forever(self) -> None:
        """Write a span that has been open too long, so history never stalls."""
        while True:
            await asyncio.sleep(SPAN_SECONDS)
            cutoff = time.monotonic() - SPAN_SECONDS
            if not any(span.started <= cutoff for span in self._spans.values()):
                continue
            async with self._seq_lock:
                keys = [k for k, span in self._spans.items() if span.started <= cutoff]
                spans = [self._spans.pop(key) for key in keys]
                if spans:
                    await self._write(spans)

    async def aclose(self) -> None:
        """Stop the span flusher and write whatever is still buffered."""
        flusher, self._flusher = self._flusher, None
        if flusher is not None:
            flusher.cancel()
            await asyncio.gather(flusher, return_exceptions=True)
        await self.flush()

    async def deliver(self, thread_id: str, event: dict) -> None:
        """Hand an already-persisted event to the thread's live subscribers."""
        async with self._lock:
            queues = list(self._subscribers.get(thread_id, ()))
        for queue in queues:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # A slow subscriber (e.g. one still replaying a huge backlog)
                # must not break the turn that is producing events; drop the
                # oldest entry so the live stream keeps flowing.
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                queue.put_nowait(event)

    async def subscribe(self, thread_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=4096)
        async with self._lock:
            self._subscribers[thread_id].add(queue)
        return queue

    async def unsubscribe(self, thread_id: str, queue: asyncio.Queue) -> None:
        async with self._lock:
            self._subscribers[thread_id].discard(queue)
            if not self._subscribers[thread_id]:
                self._subscribers.pop(thread_id, None)

    def encode(self, event: dict) -> str:
        return json.dumps(event, ensure_ascii=False)
