"""ThreadService: thread registry, turn orchestration and the state machine.

sandbox_state: none -> creating -> running -> paused -> killed
agent_state:   idle | running | cancelling | error
"""

import asyncio
import contextlib
import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Callable

import httpx
from ankaloop.client.exceptions import (
    AuthenticationError,
    ConnectionError as AnkaloopConnectionError,
    PromptError,
    ServerError,
    SessionError,
    TimeoutError as AnkaloopTimeoutError,
)

from .attachments import (
    attachment_meta,
    build_image_note,
    thread_llm_provider,
)
from .config import Config
from .events import EventBus
from .runner import AgentRunner
from .store import Store, now
from .titles import TitleService, is_placeholder

if TYPE_CHECKING:
    from .memory.dreamer import MemoryDreamerLoop

logger = logging.getLogger(__name__)

# After a dropped prompt stream the turn keeps running inside the sandbox
# (`runner.recover_turn` polls GET /sessions/{id}/turns/{turn_id}); these
# bounds how long we keep polling before giving up.
RECOVER_POLL_SECONDS = 5.0
# How long a turn may stay non-terminal before it is called dead. An hour: long
# agent turns (a 60-minute build, a big review) are expected and must never be
# cut off, while a genuinely wedged turn is still surfaced within a bounded time.
RECOVER_TIMEOUT_SECONDS = 3600.0
TERMINAL_TURN_STATUSES = ("completed", "failed", "cancelled")
# Codes carried by terminal turn.error payloads and by the non-terminal
# ``turn.recovering`` note. The two ways a stream can end early are opposites —
# too many frames to keep up with, versus no frames at all — and they need
# different handling, so they never share a code.
ERROR_STREAM_OVERFLOW = "STREAM_OVERFLOW"   # frames arriving faster than we consume them
ERROR_STREAM_LOST = "STREAM_LOST"           # connection died; the turn may still run
ERROR_STREAM_STALLED = "STREAM_STALLED"     # no frames at all for the whole stall window
ERROR_TURN_FAILED = "TURN_FAILED"           # the turn itself failed / cannot be recovered
# Placeholder for a turn whose stream died before any frame carried its id.
# The sweep treats it as "the sandbox knows a turn, we do not": it asks the
# sandbox for the current turn instead of polling an id it never had.
DISCOVERY_TURN = "turn-pending"


class _TurnStalled(Exception):
    """The prompt stream produced no frame for the whole stall window."""


class NotSteerable(RuntimeError):
    """The thread has no active turn to steer."""


class _StreamDropped(PromptError):
    """The sandbox dropped our subscription to a turn that is still running.

    Its per-turn stream queue holds 256 entries and the producer outran our
    consumer; the relay discards the subscriber and emits a ``retryable``
    overflow error frame. The turn itself keeps running in the sandbox — only
    the observation of it is lost — so this is not a failed turn and must not
    be published as a ``turn.error``.
    """


async def _iter_frames(agen, stall_seconds: float):
    """Yield frames from ``agen``, failing when the stream goes silent.

    The sandbox does send a keepalive ``ping`` every 15s while a tool runs,
    but ankaloop's HTTP client drops it before it becomes a frame, so the
    stream the control plane reads is only as busy as the turn's real events:
    a tool execution shows up as one frame when it starts and one when it
    ends. A silent stream therefore means the turn is no longer observable
    (sandbox reaped, control-plane connection half-open, agent wedged), which
    is why the window is a whole hour. Without this the ``async for`` would
    block forever and the thread would stay busy with no terminal event.

    The wait is its own task rather than ``asyncio.wait_for``: the turn raises
    ``TimeoutError`` for real failures too (a sandbox whose ``anka serve``
    never became healthy, a provider command deadline), and ``wait_for``
    reports every one of those as this watchdog's stall — which turned a
    create that failed after two minutes into "no frame for 1800s".
    """
    if stall_seconds <= 0:
        async for frame in agen:
            yield frame
        return
    step = None
    opened = asyncio.get_running_loop().time()
    try:
        while True:
            step = asyncio.ensure_future(agen.__anext__())
            done, _pending = await asyncio.wait({step}, timeout=stall_seconds)
            if not done:
                # Report both numbers: the window that expired and how long the
                # stream had actually been open. "no frame for Xs" alone reads
                # as "the turn ran for Xs", which is how a 135s failure was
                # reported as 1800s.
                elapsed = int(asyncio.get_running_loop().time() - opened)
                raise _TurnStalled(
                    f"no frame for {int(stall_seconds)}s (stream open {elapsed}s)"
                )
            try:
                frame = step.result()
            except StopAsyncIteration:
                return
            step = None
            yield frame
    finally:
        # A stalled step is left suspended mid-await; cancel it and close the
        # generator so the underlying HTTP stream is torn down instead of
        # leaking. A generator cancelled mid-await may already be closed,
        # which makes ``aclose()`` a no-op.
        if step is not None and not step.done():
            step.cancel()
            with contextlib.suppress(BaseException):
                await step
        aclose = getattr(agen, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()


def new_thread_id() -> str:
    return "t-" + uuid.uuid4().hex[:12]


# ankaloop's relay emits this code, with ``retryable: True``, when it discarded
# our subscription to the turn's event stream (its 256-entry per-turn queue
# overflowed). The turn keeps running in the sandbox; only our view of it died.
OVERFLOW_FRAME_CODE = "SLOW_CONSUMER"


def _is_stream_overflow(frame: dict) -> bool:
    """True for the frame that means "we lost the stream, not the turn".

    Deliberately narrower than "retryable": a *failed turn* also carries
    ``retryable: True`` when its provider error is retryable, and polling such
    a turn as if it might still be running would hide a real failure behind an
    hour-long recovery window. Only the overflow code describes a lost
    subscription.
    """
    if frame.get("type") != "error" or not frame.get("retryable"):
        return False
    return frame.get("code") in (None, OVERFLOW_FRAME_CODE)


def _error_text(exc: BaseException) -> str:
    """Human-readable error for turn.error payloads.

    Some wrapped exceptions render as an empty or trailing-colon message
    (e.g. ``PromptError("Stream failed: ")`` wrapping ``httpx.ReadTimeout``,
    whose ``str()`` is empty), so fall back to the exception class name.
    """
    text = str(exc).strip()
    if text and not text.endswith(":"):
        return text
    return f"{type(exc).__name__}: {text}".rstrip(": ").rstrip() or type(exc).__name__


def _turn_error_status(exc: BaseException) -> int | None:
    """HTTP status code carried by a recovery error, if any."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def _is_session_load_failure(exc: BaseException) -> bool:
    """True when the sandbox could not load the session snapshot.

    ankaloop reports a corrupt or unreadable session file as a ``ServerError``
    with HTTP 500 and a message like ``Could not load session <id>: Unterminated
    string ...``. A 500 response is normally transient, but retrying a broken
    snapshot for the full recovery window only hides the real error.
    """
    text = str(exc).lower()
    return "could not load session" in text or "failed to load session" in text


def _is_transient_recovery_error(exc: BaseException) -> bool:
    """Whether a recovery poll error should be retried until the deadline.

    Auth failures, session-load failures and other 4xx responses will not fix
    themselves: retrying them for the full recovery window only hides the real
    error. Connection/timeout errors and 5xx responses are transient.
    """
    if isinstance(exc, (AuthenticationError, SessionError)):
        return False
    if _is_session_load_failure(exc):
        return False
    status = _turn_error_status(exc)
    if status is not None:
        return status >= 500 or status in (408, 429)
    if isinstance(exc, (AnkaloopConnectionError, AnkaloopTimeoutError,
                        ConnectionError, TimeoutError)):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    # Ankaloop reports a request it could not complete after retries as a
    # ServerError with no HTTP status; treat that as a transient transport error.
    if isinstance(exc, ServerError):
        return True
    return False


def work_branch(thread_id: str, title: str) -> str:
    """Agent work branch, generated once at thread creation (§9.1 step 5)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:24].rstrip("-")
    return f"anka/{thread_id.removeprefix('t-')[:8]}-{slug or 'thread'}"


# Rough chars-per-token ratio used to estimate output tokens from streamed
# text. The sandbox's stream frames carry no usage (ankaloop's ``complete``
# frame is {type, turn_id, status} only), so tokens/s is an estimate and the
# UI renders it with a "~". ASCII-heavy output sits near 4 chars/token and CJK
# near 1, hence the midpoint.
CHARS_PER_TOKEN = 3.0


class _SpeedTracker:
    """Measure per-LLM-response speed from the frame stream a turn relays.

    A turn with tool calls contains several LLM responses: the model streams an
    answer segment, calls tools, then streams the next segment. Consecutive
    ``chunk`` frames form one segment; any other frame (tool, terminal) ends it.

    * ``ttft_ms`` — first chunk minus the segment's start: the turn's first
      frame for the opening segment, the previous non-chunk frame afterwards
      (the next LLM call starts as soon as the tool result is in).
    * ``tokens_per_second`` — estimated tokens (chars / CHARS_PER_TOKEN) over
      the segment's streaming span (first to last chunk): the generation rate
      the provider sustains, TTFT excluded.

    Only ``chunk`` frames count as text: reasoning is a separate channel the UI
    shows collapsed, and mixing it in would inflate the answer's rate. Timing
    uses frame-arrival times at the control plane (``time.monotonic``), so TTFT
    and span share one clock and include relay buffering.
    """

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._segments: list[dict] = []
        self._seg: dict | None = None
        # When the next LLM call was (roughly) issued: the tracker starts just
        # before the prompt stream opens, and every non-chunk frame means the
        # agent went back to the model (tool result in, next call starting).
        self._mark = self._loop.time()

    def on_frame(self, frame: dict) -> None:
        """Record one relayed frame; chunk frames extend the open segment."""
        stamp = self._loop.time()
        if frame.get("type") == "reasoning":
            # Reasoning streams on its own channel while the same response is
            # still being produced: it is not a new LLM call, so it must not
            # move the wait start (TTFT) or close the answer segment.
            return
        if frame.get("type") == "chunk" and frame.get("content"):
            seg = self._seg
            if seg is None:
                seg = self._seg = {"start": self._mark, "first": stamp,
                                   "last": stamp, "chars": 0}
            seg["chars"] += len(frame["content"])
            seg["last"] = stamp
            return
        # Any other frame ends the open segment and starts the wait for the
        # next response (tool call, terminal, error).
        self._close_segment()
        self._mark = stamp

    def _close_segment(self) -> None:
        seg, self._seg = self._seg, None
        if seg is None or not seg["chars"]:
            return
        span_ms = max(1.0, (seg["last"] - seg["first"]) * 1000)
        tokens = seg["chars"] / CHARS_PER_TOKEN
        self._segments.append({
            "ttft_ms": round((seg["first"] - seg["start"]) * 1000),
            "chars": seg["chars"],
            "tokens": round(tokens),
            "tokens_per_second": round(tokens / (span_ms / 1000), 1),
        })

    def metrics(self) -> list[dict] | None:
        """Segments measured so far; None when nothing streamed."""
        self._close_segment()
        return self._segments or None


def thread_llm_overrides(model_id: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """Validate a thread's LLM selection: a provider model row + optional effort.

    Returns the stored pair; empty values mean "use the resolved provider"
    (project default -> global default -> env). The effort must be one of
    ankaloop's levels. ``model_id`` existence is checked by the caller, which
    has the store.
    """
    mid = (model_id or "").strip()
    e = (effort or "").strip().lower()
    if e:
        from ankaloop.llm import REASONING_EFFORT_LEVELS

        if e not in REASONING_EFFORT_LEVELS:
            allowed = ", ".join(sorted(REASONING_EFFORT_LEVELS))
            raise ValueError(f"unsupported effort {effort!r}; expected one of: {allowed}")
    return mid or None, e or None


class ThreadService:
    def __init__(self, config: Config, store: Store, bus: EventBus, runner: AgentRunner,
                 dreamer: "MemoryDreamerLoop | None" = None,
                 titles: TitleService | None = None) -> None:
        self.config = config
        self.store = store
        self.bus = bus
        self.runner = runner
        # Names placeholder-titled threads with the LLM after a turn; a
        # service built without one simply never renames anything.
        self.titles = titles or TitleService(config, store, bus)
        # When present, archive() asks the dreamer loop (P3) for one extra
        # memory consolidation pass so the archived thread's conclusions make
        # it into MEMORY.md.
        self.dreamer = dreamer
        # Called with (thread_id, turn_id, final_text) when a turn completes;
        # build_app points it at the home agent (DESIGN.md §4.3 dispatch).
        self.on_turn_complete: Callable[[str, str | None, str], None] | None = None
        # Called with (thread_id, status, error) for every terminal outcome
        # ("completed" | "failed" | "cancelled"); build_app points it at the
        # completion notifier.
        self.on_turn_finished: Callable[[str, str, str | None], None] | None = None
        # None reserves a turn while send() publishes its user message, before
        # the worker task can be constructed.
        self._turn_tasks: dict[str, asyncio.Task | None] = {}
        self._turn_locks: dict[str, asyncio.Lock] = defaultdict_lock()
        self._ready_events: dict[str, list[dict]] = {}

    def _lock_for(self, thread_id: str) -> asyncio.Lock:
        return self._turn_locks[thread_id]

    # -- CRUD --------------------------------------------------------------

    def create_thread(self, *, title: str = "New thread", origin: str = "web",
                      template: str | None = None, repo_url: str | None = None,
                      project_id: str | None = None, skills: list[str] | None = None,
                      mcp_servers: list[str] | None = None,
                      notify_on_complete: bool = False,
                      model_id: str | None = None, effort: str | None = None) -> dict:
        # Per-thread LLM selection: one of a provider's enabled models (its
        # model, limits and effort travel with the provider's endpoint —
        # ankaloop's size heuristics guess wrong for custom model names), plus
        # an optional effort override on top. Empty = the resolved provider's
        # default model (project default -> global default -> env).
        llm_model_id, llm_effort = thread_llm_overrides(model_id, effort)
        if llm_model_id and self.store.get_provider_model(llm_model_id) is None:
            raise ValueError(f"unknown model {llm_model_id!r}")
        tid = new_thread_id()
        # A caller-supplied name is the user's own; the placeholder is not.
        titled = 0 if is_placeholder(title) else 1
        thread = self.store.create_thread(
            thread_id=tid, title=title, origin=origin, titles_generated=titled,
            template=template, repo_url=repo_url,
            project_id=project_id,
            branch=work_branch(tid, title) if project_id else None,
            skills=skills or None,
            mcp_servers=mcp_servers or None,
            notify_on_complete=notify_on_complete,
            llm_model_id=llm_model_id,
            llm_effort=llm_effort,
        )
        return thread

    def get_thread(self, thread_id: str) -> dict | None:
        return self.store.get_thread(thread_id)

    def list_threads(self, *, include_archived: bool = False, limit: int = 100,
                     offset: int = 0) -> tuple[list[dict], int]:
        return self.store.list_threads(include_archived=include_archived, limit=limit, offset=offset)

    def board(self, *, home: dict | None = None) -> dict:
        """Every thread with the column the board puts it in.

        The columns are derived, not stored: a thread's agent state only says
        whether a turn is running, so what the user actually needs to see —
        "the agent answered, it is my turn", "it stopped with an error" —
        comes from the newest message-like event of the thread, which is the
        end of its latest turn (or a request whose turn never reported back).
        That also keeps the board right for threads whose control plane
        restarted or whose turn was recovered after a dropped stream.
        """
        items = [self._board_item(t) for t in self.store.list_live_threads()]
        if home is not None:
            items.append(self._board_item(home, kind="home"))
        items.sort(key=lambda t: t["last_active_at"] or 0, reverse=True)
        return {"threads": items}

    @staticmethod
    def _board_item(thread: dict, *, kind: str = "thread") -> dict:
        agent_state = thread.get("agent_state") or "idle"
        last_event = thread.get("last_event_type")
        if thread.get("archived_at") is not None:
            column, label = "done", "Archived"
        elif agent_state in ("running", "cancelling"):
            column, label = "progress", "Working"
        elif agent_state == "error" or last_event == "turn.error":
            column, label = "needs_you", "Failed"
        elif last_event in ("assistant.message", "turn.cancelled"):
            column, label = "waiting", "Answered"
        elif thread.get("current_turn_id"):
            column, label = "progress", "Working"
        elif kind == "thread" and not last_event:
            # No message and no turn ever recorded: created, never used.
            column, label = "todo", "Not started"
        else:
            column, label = "done", "Finished"
        return {
            "id": thread.get("id"),
            "title": thread.get("title") or "Untitled",
            "kind": kind,
            "column": column,
            "status": label,
            "project_id": thread.get("project_id"),
            "project_name": thread.get("project_name"),
            "branch": thread.get("branch"),
            "origin": thread.get("origin"),
            "sandbox_state": thread.get("sandbox_state"),
            "agent_state": agent_state,
            "created_at": thread.get("created_at"),
            "last_active_at": thread.get("last_active_at"),
            "last_message_at": thread.get("last_message_at"),
        }

    def rename_thread(self, thread_id: str, title: str) -> None:
        """Rename a thread; the name is the user's, so titles never overwrite it."""
        if self.store.get_thread(thread_id) is None:
            raise KeyError(thread_id)
        self.store.update_thread(thread_id, title=title, titles_generated=1)

    def set_skills(self, thread_id: str, skills: list[str]) -> dict:
        """Replace the thread's bound skills (the next turn picks them up).

        No sandbox is touched. The prompt prefix follows the binding from the
        next turn, but the skills pushed into a sandbox are decided at create
        time (docs/SKILLS.md §5.5), so a newly mounted skill only becomes
        visible in a new sandbox; a running one keeps the files it got.
        """
        if self.store.get_thread(thread_id) is None:
            raise KeyError(thread_id)
        self.store.update_thread(thread_id, skills_json=json.dumps(list(skills)))
        return self.store.get_thread(thread_id)  # type: ignore[return-value]

    def set_mcp_servers(self, thread_id: str, names: list[str]) -> dict:
        """Replace the thread's MCP servers (an empty list means "all enabled").

        Applies from the thread's next sandbox (re)start: the runner renders
        the sandbox config.toml at creation and again on every resume, which
        is where ankaloop reads ``[servers.*]`` from.
        """
        if self.store.get_thread(thread_id) is None:
            raise KeyError(thread_id)
        self.store.update_thread(thread_id, mcp_json=json.dumps(list(names)))
        return self.store.get_thread(thread_id)  # type: ignore[return-value]

    # -- turns -------------------------------------------------------------

    async def send(self, thread_id: str, text: str, *, images: list | None = None) -> dict:
        """Record the user message and start a turn in the background.

        ``images`` are decoded :class:`~ankacloud.attachments.DecodedImage`
        values; each is stored as an attachment and referenced by metadata in
        the ``user.message`` event (never inlined into the event payload).
        """
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)
        if thread["archived_at"] is not None:
            raise ValueError("thread is archived")
        if self._lock_for(thread_id).locked():
            raise RuntimeError("thread is busy running a turn")
        # Reserve the turn before publishing the user message. The worker's
        # lock cannot cover this entry window because the task does not exist
        # yet; the task table closes it and makes a second send fail closed.
        if thread_id in self._turn_tasks:
            raise RuntimeError("thread is busy running a turn")
        self._turn_tasks[thread_id] = None
        # A thread is named by its first turn: that message gets the thread a
        # provisional name before the turn starts, and the model makes the name
        # final when that turn ends. A later turn asks the model only about that
        # same message, so the name it has is the one it keeps; renaming is the
        # user's.
        naming = thread["titles_generated"] == 0
        try:
            attachments = [
                attachment_meta(self.store.create_attachment(
                    thread_id=thread_id, name=image.name, mime=image.mime, data=image.data,
                ))
                for image in (images or [])
            ]
            self.store.update_thread(thread_id, last_active_at=now())
            payload: dict = {"content": text}
            if attachments:
                payload["attachments"] = attachments
            await self.bus.publish(
                thread_id=thread_id, turn_id=None, type="user.message", payload=payload
            )
            if naming:
                # The completion push is sent when the turn ends, which may be
                # before any model call answers — or never, if this turn fails.
                # The message is recorded first: it is what the turn titles from.
                # Best effort, never a blocker.
                try:
                    seed_text = text or (attachments[0]["name"] if attachments else text)
                    await self.titles.seed(thread_id, seed_text)
                except Exception:  # noqa: BLE001 — a title is cosmetic
                    logger.warning("seeding a title failed for %s", thread_id, exc_info=True)
            task = asyncio.create_task(self._run_turn(
                thread_id, text, title=naming, attachments=attachments,
            ))
            self._turn_tasks[thread_id] = task
            return self.store.get_thread(thread_id)  # type: ignore[return-value]
        except BaseException:
            self._turn_tasks.pop(thread_id, None)
            raise

    async def steer(self, thread_id: str, text: str) -> dict:
        """Add an instruction to the thread's running turn; starts no new turn."""
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)
        if thread["archived_at"] is not None:
            raise ValueError("thread is archived")
        if not self._lock_for(thread_id).locked():
            raise NotSteerable("thread is not running a turn")
        accepted = await self.runner.steer(thread, text)
        if not accepted:
            raise NotSteerable("no active turn in the sandbox")
        turn_id = thread.get("current_turn_id")
        await self.bus.publish(
            thread_id=thread_id, turn_id=turn_id, type="user.steered", payload={"content": text}
        )
        return {"ok": True, "accepted": True, "turn_id": turn_id}

    async def _run_turn(self, thread_id: str, text: str, *, title: bool = True,
                        attachments: list[dict] | None = None) -> None:
        try:
            await self._run_turn_inner(thread_id, text, attachments=attachments)
        finally:
            if self._turn_tasks.get(thread_id) in (None, asyncio.current_task()):
                self._turn_tasks.pop(thread_id, None)
            # Publish the deferred terminal events (assistant.message) before
            # scheduling the title: the title task reads that answer from the
            # event log, and scheduling first lets it run before the row exists.
            await self._publish_ready_events(thread_id)
            # A naming turn generates the title once it ends; a turn that finds
            # nothing to name (a failed turn before the answer, a title already
            # final) is a no-op, and the thread's next turn names it.
            if title:
                self.titles.schedule(thread_id)

    async def _compose_image_prompt(self, thread: dict, text: str,
                                    attachments: list[dict]) -> str:
        """Turn attached images into sandbox files plus a prompt note.

        The vision description comes from the thread's own provider; the files
        are written into the sandbox so the agent can process them with tools.
        """
        images = []
        for attachment in attachments:
            full = self.store.get_attachment(attachment["id"])
            if full is None:
                continue
            images.append({**attachment_meta(full), "data": full["data"]})
        if not images:
            return text
        paths = await self.runner.prepare_attachments(thread, attachments)
        provider = thread_llm_provider(self.store, self.config, thread)
        note = await build_image_note(images, provider=provider, paths=paths)
        return f"{note}\n\n{text}" if text else note

    async def _run_turn_inner(self, thread_id: str, text: str, *,
                              attachments: list[dict] | None = None) -> None:
        lock = self._lock_for(thread_id)
        async with lock:
            thread = self.store.get_thread(thread_id) or {}
            self.store.update_thread(thread_id, agent_state="running")
            turn_id = None
            start_published = False
            assistant_text: list[str] = []
            had_error = False
            speed = _SpeedTracker()
            try:
                if attachments:
                    text = await self._compose_image_prompt(thread, text, attachments)
                frames = _iter_frames(self.runner.prompt(thread, text), self.config.turn_stall_seconds)
                async for frame in frames:
                    speed.on_frame(frame)
                    ftype = frame.get("type", "chunk")
                    # ankaloop's HTTP client drops the NDJSON `start` frame, so
                    # capture turn_id from any frame that carries one and emit a
                    # single synthetic turn.start.
                    frame_turn = frame.get("turn_id")
                    if frame_turn and frame_turn != turn_id:
                        turn_id = frame_turn
                        self.store.update_thread(thread_id, current_turn_id=turn_id)
                    if turn_id and not start_published:
                        start_published = True
                        await self.bus.publish(
                            thread_id=thread_id, turn_id=turn_id, type="turn.start",
                            payload={"turn_id": turn_id},
                        )
                    if ftype == "start":
                        continue
                    if ftype == "chunk" and frame.get("content"):
                        assistant_text.append(frame["content"])
                    if ftype == "error":
                        if _is_stream_overflow(frame):
                            # Our subscription was dropped, not the turn: the
                            # sandbox keeps running it. Publishing turn.error
                            # here would both tell the user a running turn
                            # failed and stop the polling that could still pick
                            # up its real outcome.
                            raise _StreamDropped(
                                f"event stream dropped mid-turn (turn {turn_id or 'unknown'} "
                                f"still running in the sandbox)",
                                code=str(frame.get("code") or OVERFLOW_FRAME_CODE),
                            )
                        had_error = True
                        # ankaloop's error frame carries no turn_id of its own;
                        # without one the terminal event cannot be matched to
                        # its turn: the stream subscriber (Telegram) never
                        # finalizes that turn's message and turn_terminal_type()
                        # cannot see it.
                        frame = {"turn_id": turn_id, **frame}
                    await self.bus.publish(
                        thread_id=thread_id, turn_id=turn_id,
                        type=_event_type(ftype), payload=frame,
                    )
            except asyncio.CancelledError:
                # The task itself was cancelled (cancel endpoint, archive, or
                # the control plane shutting down). The in-sandbox turn may
                # still be running or already finished — poll once and surface
                # the real outcome instead of always claiming "cancelled".
                result = None
                if turn_id:
                    try:
                        result = await asyncio.wait_for(
                            self.runner.recover_turn(thread, turn_id, allow_create=False), timeout=8
                        )
                    except BaseException:  # noqa: BLE001 — best effort during teardown
                        result = None
                if result and result.get("status") in TERMINAL_TURN_STATUSES:
                    await self._apply_turn_result(thread_id, turn_id, result, thread)
                else:
                    self.store.update_thread(thread_id, agent_state="idle")
                    await self._publish_when_ready(
                        thread_id, turn_id=turn_id, type="turn.cancelled", payload={}
                    )
                    self._turn_finished(thread_id, "cancelled")
                raise
            except _StreamDropped as exc:
                # The subscription to the turn's stream was discarded because
                # we could not keep up; the turn itself is still running. Say
                # so with a non-terminal note (the UI shows "recovering", not
                # "failed") and poll with the full long-turn window — an hour
                # of work must be allowed to finish.
                logger.warning(
                    "turn stream overflowed for %s (turn %s): %s",
                    thread_id, turn_id or "<unknown>", _error_text(exc),
                )
                code = (
                    ERROR_STREAM_OVERFLOW
                    if getattr(exc, "code", None) == OVERFLOW_FRAME_CODE
                    else ERROR_STREAM_LOST
                )
                await self.bus.publish(
                    thread_id=thread_id, turn_id=turn_id, type="turn.recovering",
                    payload={
                        "turn_id": turn_id,
                        "error": "event stream interrupted; still polling the turn",
                        "code": code,
                        "retryable": True,
                    },
                )
                if turn_id is None:
                    self.store.update_thread(thread_id, current_turn_id=DISCOVERY_TURN)
                    turn_id = DISCOVERY_TURN
                if turn_id == DISCOVERY_TURN:
                    await self._discover_dropped_turn(thread_id, thread, exc, code=code)
                    return
                await self._recover_dropped_turn(
                    thread_id, thread, turn_id, exc, code=code,
                )
                return
            except PromptError as exc:
                # The stream dropped (e.g. read timeout during a long tool
                # call), but the turn keeps running inside the sandbox. Poll
                # its status and surface the real outcome instead of failing.
                logger.warning(
                    "stream failed for %s (turn %s): %s",
                    thread_id, turn_id or "<unknown>", _error_text(exc),
                )
                if turn_id is None:
                    # No frame ever carried a turn id, so there is nothing to
                    # poll. The turn may still have started in the sandbox
                    # (a slow first model call outliving the stream timeout),
                    # so keep the pointer for sweep_interrupted_turns() instead
                    # of dropping it and leaving the thread busy with no
                    # terminal event.
                    self.store.update_thread(thread_id, current_turn_id=DISCOVERY_TURN)
                    turn_id = DISCOVERY_TURN
                if turn_id == DISCOVERY_TURN:
                    await self._discover_dropped_turn(
                        thread_id, thread, exc, code=ERROR_STREAM_LOST,
                    )
                    return
                await self._recover_dropped_turn(
                    thread_id, thread, turn_id, exc, code=ERROR_STREAM_LOST,
                )
                return
            except _TurnStalled as exc:
                # Nothing at all came back for the whole stall window: the turn
                # is no longer observable. Poll once with the shorter stall
                # window so the thread is finalized either way.
                logger.warning("turn stream stalled for %s (turn %s): %s",
                               thread_id, turn_id or "<unknown>", exc)
                await self._recover_dropped_turn(
                    thread_id, thread, turn_id,
                    PromptError(f"Stream stalled: {exc}"),
                    timeout=self.config.turn_stall_recover_seconds,
                    code=ERROR_STREAM_STALLED,
                )
                return
            except Exception as exc:
                logger.exception("turn failed for %s", thread_id)
                # Clear the turn pointer too: leaving it set makes the busy
                # state sticky and lets the sweep re-report a finished turn.
                self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
                await self._publish_turn_error(thread_id, turn_id, _error_text(exc))
                return
            if had_error:
                self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
                # The error frame was already published; the push names the
                # thread, not the message.
                self._turn_finished(thread_id, "failed")
            else:
                full_text = "".join(assistant_text)
                # bus.publish persists the event; no separate append needed
                self.store.update_thread(
                    thread_id, agent_state="idle", current_turn_id=None, last_active_at=now()
                )
                metrics = speed.metrics()
                payload = {"content": full_text}
                if metrics:
                    # Per-LLM-response speed (see _SpeedTracker): one entry per
                    # streamed answer segment, rendered under the answer.
                    payload["speed"] = metrics
                await self._publish_when_ready(
                    thread_id, turn_id=turn_id, type="assistant.message",
                    payload=payload,
                )
                self._turn_completed(thread_id, turn_id, full_text)
                self._turn_finished(thread_id, "completed")
            # Best-effort session backup after each turn.
            try:
                await self.runner.backup_session(thread)
            except Exception:
                logger.warning("session backup failed", exc_info=True)
            if self._turn_tasks.get(thread_id) is asyncio.current_task():
                self._turn_tasks.pop(thread_id, None)

    async def _recover_dropped_turn(
        self, thread_id: str, thread: dict, turn_id: str | None, exc: PromptError,
        *, timeout: float | None = None, code: str = ERROR_STREAM_LOST,
    ) -> None:
        """Surface the real outcome of a turn whose stream dropped mid-flight."""
        if not turn_id:
            # No turn id was ever seen, so there is nothing to poll; the
            # request likely failed before the turn started server-side.
            self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
            await self._publish_turn_error(thread_id, None, _error_text(exc), code=code)
            return

        window = RECOVER_TIMEOUT_SECONDS if timeout is None else timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + window
        logger.warning("recovering %s turn %s by polling the sandbox", thread_id, turn_id)
        result: dict | None = None
        last_error: str | None = None
        while True:
            try:
                result = await self.runner.recover_turn(thread, turn_id)
            except Exception as poll_exc:
                text = _error_text(poll_exc)
                logger.warning(
                    "recovery poll failed for %s turn %s: %s", thread_id, turn_id, text
                )
                if not _is_transient_recovery_error(poll_exc):
                    # Auth/session/4xx failures will not heal by waiting an
                    # hour: surface the real error and release the thread now.
                    self.store.update_thread(
                        thread_id, agent_state="error", current_turn_id=None
                    )
                    await self._publish_turn_error(thread_id, turn_id, text, code=code)
                    return
                last_error = text
                result = None
            else:
                if result and result.get("status") in TERMINAL_TURN_STATUSES:
                    break
            if loop.time() >= deadline:
                result = None
                break
            # Never oversleep past the window: a short stall window must still
            # finalize the turn instead of waiting a full poll interval.
            await asyncio.sleep(max(0.0, min(RECOVER_POLL_SECONDS, deadline - loop.time())))

        if result and result.get("status") in TERMINAL_TURN_STATUSES:
            await self._apply_turn_result(thread_id, turn_id, result, thread)
            return
        # Poll window expired or the turn record is gone (e.g. handle
        # evicted): fall back to an explicit failure instead of hanging.
        self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
        await self._backfill_tool_events(thread_id, thread, turn_id)
        message = (
            f"event stream lost and turn {turn_id} did not finish within the "
            f"{int(window)}s recovery window"
        )
        if last_error:
            message = f"{message}: {last_error}"
        await self._publish_turn_error(thread_id, turn_id, message, code=code)
        await self._backup_after_turn(thread)

    async def _discover_dropped_turn(self, thread_id: str, thread: dict, exc: PromptError,
                                     *, code: str = ERROR_STREAM_LOST) -> None:
        """Finalize a turn whose stream died before any frame carried its id.

        The sandbox may still have started the turn (a slow first model call
        outliving the stream timeout), and its durable timeline records which
        turn that was. Adopt that id and recover normally; when the timeline
        shows nothing, the turn never started and the failure is the truth.
        """
        newest: str | None = None
        try:
            for event in await self.runner.timeline(thread, limit=200):
                data = event.get("data") or {}
                if data.get("turn_id"):
                    newest = data["turn_id"]  # newest last
        except Exception:
            logger.warning("timeline lookup failed for %s", thread_id, exc_info=True)
        if newest and self.store.turn_terminal_type(thread_id, newest) is None:
            logger.info("%s: adopted turn %s from the sandbox timeline", thread_id, newest)
            self.store.update_thread(thread_id, current_turn_id=newest)
            await self._recover_dropped_turn(thread_id, thread, newest, exc, code=code)
            return
        self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
        await self._publish_turn_error(thread_id, None, _error_text(exc), code=code)

    async def _apply_turn_result(
        self, thread_id: str, turn_id: str, result: dict, thread: dict
    ) -> None:
        """Surface one polled terminal result as events + thread state.

        Shared by the dropped-stream recovery, the cancelled-task handler and
        the interrupted-turn sweep. Skips re-publishing a terminal event that
        already went out for this turn (e.g. a "(cancelled)" note from a
        dying process) so the real outcome can still be added afterwards.
        """
        status = result.get("status")
        already = self.store.turn_terminal_type(thread_id, turn_id)
        # Re-publish tool call events the stream lost before the terminal
        # event, so they replay in order inside the same turn's tool group.
        await self._backfill_tool_events(thread_id, thread, turn_id)
        if status == "completed":
            self.store.update_thread(
                thread_id, agent_state="idle", current_turn_id=None, last_active_at=now()
            )
            if already != "turn.complete":
                await self.bus.publish(
                    thread_id=thread_id, turn_id=turn_id,
                    type="turn.complete", payload={"turn_id": turn_id},
                )
                await self._publish_when_ready(
                    thread_id, turn_id=turn_id,
                    type="assistant.message", payload={"content": result.get("response") or ""},
                )
                self._turn_completed(thread_id, turn_id, result.get("response") or "")
        elif status == "failed":
            envelope = result.get("error_envelope") or {}
            error = result.get("error") or envelope.get("message") or "turn failed"
            self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
            if already != "turn.error":
                await self._publish_turn_error(thread_id, turn_id, error)
        elif status == "cancelled":
            self.store.update_thread(thread_id, agent_state="idle", current_turn_id=None)
            if already != "turn.cancelled":
                await self._publish_when_ready(
                    thread_id, turn_id=turn_id, type="turn.cancelled", payload={}
                )
        self._turn_finished(thread_id, status or "failed", result.get("error"))
        await self._backup_after_turn(thread)

    async def _publish_turn_error(self, thread_id: str, turn_id: str | None, error: str,
                                  *, code: str = ERROR_TURN_FAILED) -> None:
        """Publish a failed turn's terminal event, always tied to its turn.

        A turn error without a ``turn_id`` is invisible to
        ``turn_terminal_type()`` and to subscribers that key on the turn
        (Telegram finalizes its placeholder message on the terminal event).
        ``code`` separates "the turn itself failed" from "we lost the stream and
        could not confirm the outcome", which need different words in the UI.
        """
        await self._publish_when_ready(
            thread_id, turn_id=turn_id, type="turn.error",
            payload={"turn_id": turn_id, "error": error, "code": code},
        )
        self._turn_finished(thread_id, "failed", error)

    def _owns_turn_lock(self, thread_id: str) -> bool:
        lock = self._lock_for(thread_id)
        return lock.locked() and self._turn_tasks.get(thread_id) is asyncio.current_task()

    async def _publish_when_ready(self, thread_id: str, **event) -> None:
        """Publish terminal events only after this worker releases its turn.

        A subscriber can send the next message immediately on seeing a terminal
        event. Defer just that public signal, not the thread's terminal state or
        any turn work, until both the lock and task registration are gone.
        Recovery after a restart owns no local task and publishes immediately.
        """
        if self._owns_turn_lock(thread_id):
            self._ready_events.setdefault(thread_id, []).append(event)
        else:
            await self.bus.publish(thread_id=thread_id, **event)

    async def _publish_ready_events(self, thread_id: str) -> None:
        for event in self._ready_events.pop(thread_id, []):
            await self.bus.publish(thread_id=thread_id, **event)

    def _turn_completed(self, thread_id: str, turn_id: str | None, text: str) -> None:
        if self.on_turn_complete is None:
            return
        try:
            self.on_turn_complete(thread_id, turn_id, text)
        except Exception:
            logger.warning("turn-complete hook failed for %s", thread_id, exc_info=True)

    def _turn_finished(self, thread_id: str, status: str, error: str | None = None) -> None:
        """Every terminal path ends here, so a push covers each outcome once."""
        if self.on_turn_finished is None:
            return
        try:
            self.on_turn_finished(thread_id, status, error)
        except Exception:
            logger.warning("turn-finished hook failed for %s", thread_id, exc_info=True)

    async def _backfill_tool_events(self, thread_id: str, thread: dict, turn_id: str) -> None:
        """Re-publish tool call events a dropped stream never delivered.

        Tool frames that stream after the drop never reach the DB, so the web
        UI keeps showing those calls as "Running" forever even though the turn
        completed. The sandbox persists metadata-only tool.call_start /
        tool.call_complete events in its session timeline; publish the ones
        this turn is still missing in the DB.
        """
        try:
            timeline = await self.runner.timeline(thread)
        except Exception:
            logger.warning(
                "timeline backfill failed for %s turn %s", thread_id, turn_id, exc_info=True
            )
            return
        if not timeline:
            return
        seen: set[tuple[str, str]] = set()
        after_seq = 0
        while True:
            events = self.store.get_events(thread_id, after_seq=after_seq, limit=1000)
            if not events:
                break
            for ev in events:
                payload = ev["payload"]
                if ev["type"] == "tool" and payload.get("tool_id"):
                    seen.add((payload["tool_id"], payload.get("event") or "call_start"))
            after_seq = events[-1]["seq"]
            if len(events) < 1000:
                break
        for entry in timeline:
            etype = entry.get("type")
            if etype not in ("tool.call_start", "tool.call_complete"):
                continue
            data = entry.get("data") or {}
            if data.get("turn_id") != turn_id:
                continue
            tool_id = data.get("tool_id")
            if not tool_id:
                continue
            event = "call_start" if etype == "tool.call_start" else "call_complete"
            if (tool_id, event) in seen:
                continue
            seen.add((tool_id, event))
            await self.bus.publish(
                thread_id=thread_id, turn_id=turn_id,
                type="tool", payload={"type": "tool", "event": event, **data},
            )

    async def _backup_after_turn(self, thread: dict) -> None:
        """Best-effort session backup after a (recovered) turn."""
        try:
            await self.runner.backup_session(thread)
        except Exception:
            logger.warning("session backup failed", exc_info=True)

    async def _sweep_turn(self, thread: dict, turn_id: str) -> bool:
        """Poll one orphaned turn; True when a terminal outcome was published."""
        thread_id = thread["id"]
        last_error: str | None = None
        try:
            result = await self.runner.recover_turn(thread, turn_id, allow_create=False)
        except Exception as sweep_exc:
            text = _error_text(sweep_exc)
            logger.warning(
                "sweep recovery poll failed for %s turn %s: %s", thread_id, turn_id, text
            )
            if not _is_transient_recovery_error(sweep_exc):
                self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
                await self._publish_turn_error(thread_id, turn_id, text)
                return True
            result = None
            last_error = text
        if result and result.get("status") in TERMINAL_TURN_STATUSES:
            await self._apply_turn_result(thread_id, turn_id, result, thread)
            return True
        started_at = self.store.turn_started_at(thread_id, turn_id)
        elapsed = now() - (started_at if started_at else (thread.get("last_active_at") or now()))
        if elapsed >= RECOVER_TIMEOUT_SECONDS:
            self.store.update_thread(thread_id, agent_state="error", current_turn_id=None)
            message = (
                f"turn {turn_id} did not finish within the "
                f"{int(RECOVER_TIMEOUT_SECONDS)}s recovery window"
            )
            if last_error:
                message = f"{message}: {last_error}"
            await self._publish_turn_error(thread_id, turn_id, message)
            return True
        # Still running or momentarily unreachable: retry on the next tick.
        return False

    async def sweep_interrupted_turns(self) -> int:
        """Surface outcomes of turns orphaned by a control-plane restart.

        After a restart no local task tracks the in-sandbox turn, but the DB
        still has ``current_turn_id`` pointing at it; the sandbox keeps
        running it and the web UI would show a stuck spinner (or a premature
        "(cancelled)" from the dying process) while the work actually
        completes. Poll each orphaned turn and publish its real outcome.
        """
        recovered = 0
        threads, _total = self.store.list_threads(include_archived=True, limit=100_000)
        for thread in threads:
            turn_id = thread.get("current_turn_id")
            if not turn_id or thread.get("archived_at") is not None:
                continue
            if thread["id"] in self._turn_tasks:
                continue  # tracked by this process
            if self.store.turn_terminal_type(thread["id"], turn_id) is not None:
                # A terminal event already went out; just drop the stale pointer.
                self.store.update_thread(thread["id"], current_turn_id=None)
                continue
            if thread.get("sandbox_state") not in ("running", "paused"):
                self.store.update_thread(thread["id"], agent_state="error", current_turn_id=None)
                await self._publish_turn_error(
                    thread["id"], turn_id,
                    f"sandbox {thread.get('sandbox_id') or '?'} is gone; "
                    f"turn {turn_id} can no longer be observed",
                )
                recovered += 1
                continue
            try:
                if await self._sweep_turn(thread, turn_id):
                    recovered += 1
            except Exception:
                # One bad thread must never abort the sweep for the rest.
                logger.exception("sweep recovery failed for thread %s", thread["id"])
        return recovered

    async def cancel(self, thread_id: str, *, force: bool = False) -> None:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)
        self.store.update_thread(thread_id, agent_state="cancelling")
        task = self._turn_tasks.get(thread_id)
        if task is not None and not task.done():
            task.cancel()
        try:
            await self.runner.cancel(thread, force=force)
        except Exception:
            logger.warning("cancel failed for %s", thread_id, exc_info=True)
        finally:
            self.store.update_thread(thread_id, agent_state="idle")

    async def archive(self, thread_id: str) -> None:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)
        # Archiving is idempotent: a second request (a menu left open, a
        # retried call, the Telegram binding outliving the web action) must
        # not run the backup again, kill an already-dead sandbox, publish a
        # second thread.archived or wake the dreamer once more.
        if thread.get("archived_at") is not None:
            return
        task = self._turn_tasks.get(thread_id)
        if task is not None and not task.done():
            task.cancel()
        try:
            await self.runner.backup_session(thread)
        except Exception:
            pass
        await self.runner.kill(thread)
        from .store import now

        self.store.update_thread(thread_id, archived_at=now(), agent_state="idle")
        await self.bus.publish(
            thread_id=thread_id, turn_id=None, type="thread.archived", payload={}
        )
        # P3 dreamer: fold this thread's conclusions into MEMORY.md now, so
        # they survive even if concurrent threads clobber it later (issue #23).
        if self.dreamer is not None:
            self.dreamer.request_dream()


def _event_type(frame_type: str) -> str:
    return {
        "start": "turn.start",
        "chunk": "chunk",
        "tool": "tool",
        "error": "turn.error",
        "complete": "turn.complete",
    }.get(frame_type, frame_type)


def defaultdict_lock():
    class _LockDict(dict):
        def __missing__(self, key):
            lock = asyncio.Lock()
            self[key] = lock
            return lock

    return _LockDict()