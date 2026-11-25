"""Periodic memory consolidation — the DESIGN.md P3 "dreamer".

Runs ankaloop's ``MemoryDreamer`` against the control plane's single memory
directory (``ANKACLOUD_CONFIG_DIR/memory`` — the same files the memory API and
the memory UI read and write) so the append-only events layer gets
consolidated back into MEMORY.md. First mitigation direction of issue #23:
MEMORY.md is last-writer-wins across concurrent threads; the dreamer recovers
content that a concurrent rewrite clobbered from HISTORY.md/events.

Two triggers:
- a timer (``DREAM_INTERVAL_MINUTES``, 0 disables the dreamer entirely);
- thread archival: ``ThreadService.archive`` calls ``request_dream``, which
  wakes the loop for one extra pass so the archived thread's conclusions are
  folded into MEMORY.md before its events scroll out of reach.

Upstream ``MemoryDreamer`` binds to a *project* store
(``<root>/.ankaloop/memory``); the control plane keeps everything user-scoped
in the config dir, so :class:`ConfigDirMemoryDreamer` reuses upstream's
gating/lock/state helpers (``dream.lock``, min interval, min new events,
pending-memory retry) while pointing the data access at the config-dir store.

Concurrency: the loop runs inside the control plane's asyncio loop like the
Reconciler, but ``run_once`` does blocking file/LLM work, so it is dispatched
to a thread. ``dream.lock`` serializes dreamer runs against each other.
Since the v0.5 cross-thread isolation slice (issue #23 direction 2) sandbox
agents no longer write the global MEMORY.md: their notes go to per-thread
files and reach the dreamer as ``thread-memory`` events (memory/api.py), so
the only automated writers of the global MEMORY.md are the dreamer and the
in-process home agent (issue #28), which owns global memory directly. The
home agent's MEMORY.md rewrites share ``MemoryDreamerLoop.write_lock`` with
dream passes, so a home rewrite never lands mid-pass; that serializes the two
writers but is still last-writer-wins (the home agent reads MEMORY.md
outside the lock). A dreamer pass can still race a human edit from the
memory UI (last-writer-wins).
"""

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ankaloop.llm import ChatConfig, create_llm_client
from ankaloop.memory import MemoryStore
from ankaloop.memory_dream import (
    DREAM_MAX_EVENTS,
    DREAM_MIN_INTERVAL_SECONDS,
    DREAM_MIN_NEW_EVENTS,
    DREAM_PROMPT,
    DreamRunResult,
    MemoryDreamer,
)

from ..config import Config
from ..providers import reasoning_effort_of, resolve_provider
from ..store import Store

logger = logging.getLogger(__name__)

# DESIGN.md §5 lists DREAM_INTERVAL_MINUTES; ankaloop's own dreamer gates
# passes to at most one per DREAM_MIN_INTERVAL_SECONDS (4h), so a default of
# 360 keeps the timer aligned with that internal gate. 0 disables the dreamer.
DEFAULT_DREAM_INTERVAL_MINUTES = 360


class ConfigDirMemoryDreamer(MemoryDreamer):
    """``MemoryDreamer`` semantics bound to the config-dir memory store.

    Upstream's ``run_once`` routes every read/write through
    ``get_memory_manager(project_root)``, which always resolves to a *project*
    store under ``<root>/.ankaloop/memory`` — a directory the control plane
    never uses (its memory is user-scoped, ``ANKACLOUD_CONFIG_DIR/memory``).
    This subclass skips the upstream ``__init__`` path computation, and
    reimplements the small data-access surface (events, MEMORY.md read/write)
    against one ``MemoryStore``; the gating/lock/state machinery
    (``_acquire_lock``, ``_load_state``, ``_save_state``, ``_release_lock``,
    ``_format_events``) stays upstream so a dream run here behaves exactly
    like one inside ``anka telegram``. ``run_once`` is a port of upstream
    0.18.1's version (paged batches, atomic lock takeover) and must be
    re-synced on ankaloop upgrades — same caveat as ``HttpMemoryManager``.
    """

    def __init__(
        self,
        memory_dir: Path,
        *,
        client: Any | None = None,
        model: str | None = None,
        min_interval_seconds: int = DREAM_MIN_INTERVAL_SECONDS,
        min_new_events: int = DREAM_MIN_NEW_EVENTS,
        thread_ids: set[str] | None = None,
    ) -> None:
        self.memory_dir = Path(memory_dir)
        self.state_file = self.memory_dir / "dream_state.json"
        self.lock_file = self.memory_dir / "dream.lock"
        self.min_interval_seconds = min_interval_seconds
        self.min_new_events = min_new_events
        # Thread ids whose events are sandbox-written (see _pending_events);
        # None means "no registry, consolidate everything".
        self._thread_ids = thread_ids
        self._client = client
        self._model = model
        self._store = MemoryStore(self.memory_dir)
        self._lock_token: str | None = None  # written by the inherited _acquire_lock

    def _write_memory(self, content: str) -> bool:
        return self._store.write_long_term(content)

    def _make_client(self) -> Any:
        # Upstream's fallback builds a client from ankaloop's own config.toml,
        # which is not ankacloud's Config — fail loudly instead of silently
        # using the wrong credentials/endpoint.
        raise RuntimeError(
            "ConfigDirMemoryDreamer requires an explicit LLM client; "
            "ankacloud builds one from its own Config (see MemoryDreamerLoop)"
        )

    def run_once(self) -> DreamRunResult:
        """One gated consolidation pass (upstream flow, config-dir writes).

        Ported from ankaloop 0.18.1's run_once (atomic lock takeover + paged
        event batches): the backlog is consolidated batch by batch and the
        cursor only advances over consolidated batches, so a backlog that
        grew past DREAM_MAX_EVENTS between passes is never silently skipped.
        """
        state = self._load_state()
        last_event_id = int(state.get("last_event_id", 0))
        batch = self._pending_events(last_event_id)
        if not batch:
            return DreamRunResult(ran=False, updated=False, reason="no_events")

        if len(batch) < self.min_new_events:
            return DreamRunResult(ran=False, updated=False, reason="not_enough_new_events")

        last_attempt_at = max(
            float(state.get("last_run_at", 0)),
            float(state.get("last_attempt_at", 0)),
        )
        if time.time() - last_attempt_at < self.min_interval_seconds:
            return DreamRunResult(ran=False, updated=False, reason="too_soon")

        if not self._acquire_lock():
            return DreamRunResult(ran=False, updated=False, reason="locked")

        try:
            # Pending-memory retry: if the previous pass's write_long_term
            # failed, this retries it. Inherited upstream caveat: this path is
            # gated behind the new-events/interval gates above, so a failed
            # write strands until enough new events arrive (issue: upstream).
            pending_memory = state.get("pending_memory")
            if isinstance(pending_memory, str) and pending_memory:
                pending_event_id = int(state.get("pending_event_id", last_event_id))
                if not self._write_memory(pending_memory):
                    state["last_attempt_at"] = time.time()
                    self._save_state(state)
                    return DreamRunResult(ran=True, updated=False, reason="write_failed")
                self._save_state({"last_run_at": time.time(), "last_event_id": pending_event_id})
                return DreamRunResult(ran=True, updated=True, reason="updated")

            updated_any = False
            # Consolidate every unconsolidated event, batch by batch: the
            # cursor only advances over consolidated batches (upstream flow).
            while batch:
                batch_last_event_id = max(int(event.get("id", 0)) for event in batch)
                updated_memory = self._consolidate(batch)
                if updated_memory:
                    if not self._write_memory(updated_memory):
                        self._save_state(
                            {
                                **state,
                                "last_attempt_at": time.time(),
                                "pending_memory": updated_memory,
                                "pending_event_id": batch_last_event_id,
                            }
                        )
                        return DreamRunResult(ran=True, updated=updated_any, reason="write_failed")
                    self._save_state({"last_run_at": time.time(), "last_event_id": batch_last_event_id})
                    updated_any = True
                else:
                    self._save_state({"last_run_at": time.time(), "last_event_id": batch_last_event_id})
                batch = self._pending_events(batch_last_event_id)
            return DreamRunResult(ran=True, updated=updated_any, reason="updated" if updated_any else "no_reply")
        except Exception as e:  # noqa: BLE001 — a dream failure must never take the loop down
            logger.debug("memory dream failed (non-critical): %s", e)
            return DreamRunResult(ran=True, updated=False, reason="error")
        finally:
            self._release_lock()

    def _pending_events(self, after_id: int) -> list[dict[str, Any]]:
        """Fetch the next batch of unconsolidated events (id > after_id), oldest first.

        Events a sandbox thread wrote are dropped here. The memory API stamps
        every event it receives with the thread id as ``session_id``, and
        those events are raw sandbox conversation (``/v1/history`` appends
        and thread-notes mirrors) that must not be folded into the global
        MEMORY.md every thread reads — a sandbox would otherwise promote its
        own text into global memory without review. The session id is the
        discriminator, not the tags: tags come from the client, the session
        id from the URL. They stay in the event log for the human to search.
        """
        try:
            events = self._store._sqlite.get_events_after(after_id, limit=DREAM_MAX_EVENTS)
        except Exception as e:  # noqa: BLE001 — upstream logs and continues too
            logger.debug("could not load dream events: %s", e)
            return []
        if self._thread_ids is None:
            return events
        return [event for event in events if str(event.get("session_id") or "") not in self._thread_ids]

    def _consolidate(self, events: list[dict[str, Any]]) -> str:
        existing = self._store.read_long_term().strip()
        event_text = self._format_events(events)
        client = self._client or self._make_client()
        model_override = {"model": self._model} if self._model else {}
        response = client.chat(
            messages=[
                {"role": "system", "content": DREAM_PROMPT},
                {
                    "role": "user",
                    "content": f"Existing MEMORY.md:\n\n{existing or '(empty)'}\n\nRecent events:\n\n{event_text}",
                },
            ],
            **model_override,
        )
        content = (response.content or "").strip()
        if not content or content == "NO_REPLY":
            return ""
        if "#" not in content:
            logger.debug("memory dream rejected non-Markdown response")
            return ""
        return content


class MemoryDreamerLoop:
    """Owns dreamer construction and scheduling (interval + archive wake-up).

    ``run_forever`` follows the Reconciler pattern: started via
    ``asyncio.create_task`` in the lifespan, sleeps for
    ``DREAM_INTERVAL_MINUTES`` (or until ``request_dream`` fires), tolerates
    per-pass failures. ``dream_once`` runs in a worker thread because the
    dreamer's file/LLM work is blocking and a pass can take tens of seconds.
    On shutdown the task is cancelled while a ``to_thread`` pass may still be
    running; the worker thread finishes on its own and releases ``dream.lock``
    in its finally — harmless because a pass touches only config-dir memory
    files (its own SQLite/files), never other app state.
    """

    def __init__(
        self,
        config: Config,
        *,
        store: Store | None = None,
        memory_dir: Path | None = None,
        interval_minutes: float | None = None,
        dreamer_factory: Callable[[bool], Any] | None = None,
    ) -> None:
        self.config = config
        # The provider table (global default provider), resolved per pass like
        # the home agent and sandboxes; without a store the env is the only
        # source.
        self.store = store
        root = Path(config.config_dir).expanduser()
        self.memory_dir = memory_dir or (root / "memory")
        minutes = config.dream_interval_minutes if interval_minutes is None else interval_minutes
        self.interval = float(minutes) * 60
        self._wake = asyncio.Event()
        self._dreamer_factory = dreamer_factory or self._default_dreamer
        # Held for a whole pass (read MEMORY.md -> LLM -> write); the home
        # agent's MEMORY.md rewrites take it too, so they wait for a running
        # pass instead of landing mid-pass (dream.lock only serializes
        # dreamers). Serialization only: still last-writer-wins.
        self.write_lock = threading.Lock()

    def request_dream(self) -> None:
        """Archive hook: ask for one extra consolidation pass (non-blocking).

        Safe to call from sync or async context; if the dreamer is disabled or
        the loop is not running this is simply a no-op.
        """
        self._wake.set()

    async def run_forever(self) -> None:
        if self.interval <= 0:
            logger.info("dreamer disabled: DREAM_INTERVAL_MINUTES=0")
            return
        while True:
            forced = False
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
                self._wake.clear()
                forced = True
            except asyncio.TimeoutError:
                pass
            try:
                await asyncio.to_thread(self.dream_once, forced)
            except Exception:
                logger.exception("dreamer pass failed")

    def dream_once(self, forced: bool = False) -> DreamRunResult | None:
        """Run one consolidation pass and log the outcome."""
        dreamer = self._dreamer_factory(forced)
        if dreamer is None:
            logger.info("memory dream skipped: no LLM key configured")
            return None
        with self.write_lock:
            result = dreamer.run_once()
        logger.info(
            "memory dream: ran=%s updated=%s reason=%s%s",
            result.ran, result.updated, result.reason, " (archive-triggered)" if forced else "",
        )
        return result

    def _default_dreamer(self, forced: bool) -> ConfigDirMemoryDreamer | None:
        # Same LLM precedence as the home agent and sandboxes: the global
        # default provider (resolved per pass, so a provider added or removed
        # in the web applies without a restart), else the env settings.
        provider = (resolve_provider(self.store, None) if self.store is not None else None) \
            or self.config.env_provider()
        if not provider["api_key"]:
            return None
        client = create_llm_client(
            ChatConfig(
                api_type=provider["api_type"] or "openai",
                base_url=provider["base_url"] or None,
                model=provider["model"],
                api_key=provider["api_key"],
                reasoning_effort=reasoning_effort_of(provider, self.config.llm_reasoning_effort),
            )
        )
        # An archive-triggered pass must not be bounced by the periodic
        # gates: the point is to fold the thread's conclusions in now. The
        # dreamer's own state still deduplicates (no new events -> no-op).
        return ConfigDirMemoryDreamer(
            self.memory_dir,
            client=client,
            min_interval_seconds=0 if forced else DREAM_MIN_INTERVAL_SECONDS,
            min_new_events=1 if forced else DREAM_MIN_NEW_EVENTS,
            thread_ids=self._thread_ids(),
        )

    def _thread_ids(self) -> set[str] | None:
        """Every thread id the control plane knows (archived included).

        Read per pass: threads are created and archived while the loop runs,
        and an archived thread's events are still its own.
        """
        if self.store is None:
            return None
        return {thread["id"] for thread in self.store.list_threads(include_archived=True, limit=100_000)[0]}
