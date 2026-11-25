"""Telegram channel (DESIGN.md §3.6): chat <-> thread bindings, commands, streaming.

A thin adapter over ``python-telegram-bot``'s long polling. It does not run an
agent of its own (that is ``anka telegram``, which this deliberately does not
reuse): every message is routed to the control plane —

1. a control-plane slash command (``/new``, ``/threads`` …) is handled here;
2. ``/home …`` goes to the home agent;
3. otherwise the chat's current thread (its sandbox) gets the message;
4. with no current thread the home agent answers — it decides whether to
   reply directly or dispatch with ``create_thread``, and a thread it creates
   becomes the chat's current thread.

One chat (or forum topic) has one current thread, stored in
``telegram_bindings``. Access is closed by default: only user ids listed in
``TELEGRAM_ALLOWED_USER_IDS`` are served, everything else is ignored (no
reply, so the bot is not discoverable). Without ``TELEGRAM_BOT_TOKEN`` the
channel never starts.

Thread replies are streamed: the chunks a sandbox streams are throttled into
periodic edits of one placeholder message, and the turn's end replaces it with
the final text (split at Telegram's message limit). Home agent turns publish
the same event shapes under thread id ``"home"``, but nothing renders them:
``_targets("home")`` matches no chat (a binding points at a real thread id or
at nothing), so those events have no consumer. A home reply is sent once, by
``_handle_message`` calling ``TurnStream.finish(reply)`` after the turn ends.
"""

import asyncio
import html
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from telegram import BotCommand, ReactionTypeEmoji, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..config import Config
from ..events import EventBus
from ..home.agent import HOME_SESSION_ID, HomeAgentService
from ..settings import SettingsService
from ..store import Store
from ..threads import ThreadService

logger = logging.getLogger(__name__)

# Telegram rejects longer messages; the split counts UTF-16 units.
MAX_MESSAGE_CHARS = 4096
# Live progress lines (tool calls) kept above the streamed answer.
PROGRESS_LINES = 4
# How often a running turn's placeholder is re-rendered (elapsed time).
PROGRESS_REFRESH_SECONDS = 10.0
TYPING_REFRESH_SECONDS = 4.5
# How often bound threads are checked for a turn started elsewhere (web UI).
TURN_WATCH_SECONDS = 5.0
# How long shutdown waits for the poll loop to end before cancelling it.
POLL_STOP_SECONDS = 5.0
# A completed turn publishes its final text one event after the terminal one.
ASSISTANT_WAIT_SECONDS = 0.5
TURN_DONE_REACTION = "👍"
ERROR_REACTION = "👎"
# Bot API retry policy for one call: transient network failures and 429s.
BOT_API_ATTEMPTS = 3
BOT_API_RETRY_DELAY_SECONDS = 1.0

THREAD_COMMANDS = ("new", "threads", "switch", "status", "cancel", "archive")
HOME_COMMANDS = ("home", "clear", "reset")
OTHER_COMMANDS = ("start", "help")
ALL_COMMANDS = THREAD_COMMANDS + HOME_COMMANDS + OTHER_COMMANDS

HELP_TEXT = """\
Send a message: it goes to the current thread, or to the home agent when there is none \
(the home agent can dispatch a thread for you).

/new [title] - create a thread and make it current
/threads - recent threads
/switch <id or prefix> - make a thread current
/home [text] - leave the current thread; with text, ask the home agent once
/status - current thread's state and turn
/cancel - cancel the running turn
/archive - archive the current thread
/clear - start a new home agent session (also /reset)
/help - this list"""

TURN_ERRORS = {"turn.complete": None, "turn.cancelled": "Cancelled.", "turn.error": "Error"}


# -- text helpers --------------------------------------------------------------


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units, which is what Telegram's limit counts."""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split plain text into parts within ``limit`` UTF-16 units, preferring line breaks."""
    parts: list[str] = []
    remaining = text
    while utf16_len(remaining) > limit:
        units, cut = 0, 0
        for i, ch in enumerate(remaining):
            units += 2 if ord(ch) > 0xFFFF else 1
            if units > limit:
                break
            cut = i + 1
        newline = remaining.rfind("\n", 0, cut)
        if newline > max(cut // 2, 0):
            cut = newline + 1
        parts.append(remaining[:cut].rstrip("\n"))
        remaining = remaining[cut:].lstrip("\n")
    parts.append(remaining)
    return [p for p in parts if p.strip()]


def to_html(text: str) -> str:
    """Plain text -> the HTML parse mode's escaped body.

    Only escaping, no markdown conversion: streamed chunks arrive as plain
    text and a half-rendered markdown message is worse than an honest one.
    """
    return html.escape(text, quote=False)


def _age(ts: float | None) -> str:
    if not ts:
        return "?"
    minutes = int((time.time() - ts) // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 60 * 24:
        return f"{minutes // 60}h ago"
    return f"{minutes // (60 * 24)}d ago"


def _elapsed(seconds: float) -> str:
    seconds = int(max(0, seconds))
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m{seconds % 60:02d}s"


def _tool_line(payload: dict) -> str | None:
    """One-line progress text for a ``tool`` event, or None when not notable."""
    name = str(payload.get("tool_name") or payload.get("name") or "tool")
    # Markup characters are escaped: these lines are rendered with parse_mode=HTML.
    event = payload.get("event")
    if event == "call_start":
        return f"⚙️ {html.escape(name)}"
    if event == "call_complete":
        return None  # the start line already says it; results can be huge
    if event in ("call_denied", "call_cancelled"):
        return f"⛔ {html.escape(name)} ({event.removeprefix('call_')})"
    return None


# -- streamed reply --------------------------------------------------------------


@dataclass
class _TurnView:
    """Everything shown for one turn in a chat."""

    key: str
    message_id: int | None = None
    text: str = ""  # visible answer so far
    progress: list[str] | None = None
    started: float = 0.0
    last_edit: float = 0.0
    edited_at: float = 0.0
    dirty: bool = False

    def __post_init__(self) -> None:
        if self.progress is None:
            self.progress = []

    def add_progress(self, line: str) -> None:
        assert self.progress is not None
        self.progress.append(line)
        del self.progress[:-PROGRESS_LINES]


class TurnStream:
    """Accumulate a turn's events and deliver them to a chat.

    Edits are throttled to one every ``interval`` seconds (Telegram allows
    roughly one per second per chat) and only once ``min_chars`` new
    characters arrived; the placeholder is created lazily on the first
    visible chunk so tool calls show above the answer. A final text longer
    than one Telegram message is split across messages.
    """

    def __init__(self, channel: "TelegramChannel", chat_id: int, key: str,
                 reply_to: int | None = None) -> None:
        self.channel = channel
        self.chat_id = chat_id
        self.reply_to = reply_to
        self.view = _TurnView(key=key, started=channel.monotonic())
        self._pending_chars = 0
        self._closed = False
        self._flush_task: asyncio.Task | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    def add_chunk(self, text: str) -> None:
        if not text:
            return
        self.view.text += text
        self._pending_chars += len(text)
        cfg = self.channel.config
        if self._pending_chars >= cfg.telegram_stream_min_chars:
            self.view.dirty = True
        else:
            # Small chunks still have to reach the chat: flush the tail once
            # the stream pauses (long tools, slow provider) instead of only at
            # the end of the turn.
            self._arm_flush()

    def _arm_flush(self) -> None:
        if self._flush_task is not None:
            return
        self._flush_task = asyncio.create_task(self._flush_later())

    async def _flush_later(self) -> None:
        await asyncio.sleep(self.channel.config.telegram_stream_interval_seconds)
        self._flush_task = None
        if self._pending_chars and not self._closed:
            self.view.dirty = True
            await self.tick()

    def add_progress(self, line: str) -> None:
        self.view.add_progress(line)
        self.view.dirty = True

    def _render(self) -> str:
        parts = list(self.view.progress or [])
        if self.view.text:
            parts.append(self.view.text)
        elif not parts:
            parts.append("Thinking…")
        parts.append(f"⏳ {_elapsed(self.channel.monotonic() - self.view.started)}")
        return "\n\n".join(parts)

    async def tick(self) -> None:
        """Edit the placeholder when something visible changed and it is due."""
        if self._closed:
            return
        view = self.view
        now = self.channel.monotonic()
        due = now - view.last_edit >= self.channel.config.telegram_stream_interval_seconds
        if view.dirty:
            if not due:
                return
        elif due:
            # Not due for content: only refresh the elapsed-time footer.
            if view.message_id is None or now - view.edited_at < PROGRESS_REFRESH_SECONDS:
                return
        else:
            return
        view.dirty = False
        self._pending_chars = 0
        view.last_edit = view.edited_at = now
        await self._render_message()

    async def _render_message(self) -> None:
        """Edit the placeholder (or create it), keeping only the last message's worth."""
        text = self._render()
        body = text[-MAX_MESSAGE_CHARS:] if utf16_len(text) > MAX_MESSAGE_CHARS else text
        bot = self.channel.bot
        if self.view.message_id is None:
            try:
                message = await self.channel.call(
                    lambda: bot.send_message(chat_id=self.chat_id, text=to_html(body), parse_mode="HTML",
                                             reply_parameters=self.channel.reply_parameters(self.reply_to))
                )
            except TelegramError:
                logger.warning("telegram: placeholder for %s could not be sent", self.view.key, exc_info=True)
                return
            self.view.message_id = getattr(message, "message_id", None)
            return
        try:
            await self.channel.call(
                lambda: bot.edit_message_text(chat_id=self.chat_id, message_id=self.view.message_id,
                                              text=to_html(body), parse_mode="HTML")
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.debug("telegram: edit failed for %s: %s", self.view.key, exc)

    async def finish(self, final_text: str | None = None, error: str | None = None) -> None:
        """Replace the placeholder with the final text (split if too long)."""
        if self._closed:
            return
        self._closed = True
        if self._flush_task is not None:
            self._flush_task.cancel()
            self._flush_task = None
        if final_text is not None:
            self.view.text = final_text
        parts = split_message(self.view.text.strip()) if self.view.text.strip() else []
        if error:
            parts = [f"❌ {error}"] + parts
        elif not parts:
            parts = ["(empty reply)"]
        first, rest = parts[0], parts[1:]
        bot = self.channel.bot
        if self.view.message_id is None:
            # Nothing streamed (a short reply, a command result): send it.
            await self.channel.send_text(self.chat_id, first, reply_to=self.reply_to)
        else:
            try:
                await self.channel.call(
                    lambda: bot.edit_message_text(chat_id=self.chat_id, message_id=self.view.message_id,
                                                  text=to_html(first), parse_mode="HTML")
                )
            except BadRequest as exc:
                if "not modified" not in str(exc).lower():
                    await self.channel.send_text(self.chat_id, first)
            except TelegramError:
                await self.channel.send_text(self.chat_id, first)
        for part in rest:
            await self.channel.send_text(self.chat_id, part)
        await self.channel.react(self.chat_id, self.reply_to, ERROR_REACTION if error else TURN_DONE_REACTION)


# -- command parsing ---------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    name: str
    args: str


def parse_command(text: str) -> Command | None:
    """``"/switch@anka_bot t-ab"`` -> ``Command("switch", "t-ab")``; None for prose."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    if not name or not re.fullmatch(r"[a-z0-9_]+", name):
        return None
    return Command(name, rest.strip())


# -- channel ---------------------------------------------------------------------


class TelegramChannel:
    """Owns the Telegram bot: polling, routing, commands, streaming, notify."""

    def __init__(self, config: Config, store: Store, threads: ThreadService, bus: EventBus,
                 home: HomeAgentService, *, application: Application | None = None,
                 settings: SettingsService | None = None) -> None:
        self.config = config
        # Web settings (SQLite) win over the environment; the channel is
        # reloaded when they change, so both are read through it.
        self.settings = settings
        self.store = store
        self.threads = threads
        self.bus = bus
        self.home = home
        self._application = application
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task] = set()
        self._streams: dict[tuple[int, str], TurnStream] = {}
        self._typing: dict[int, asyncio.Task] = {}
        # Threads whose turn was started outside the channel (e.g. from the
        # web) are picked up here so their progress still streams.
        self._adopted: set[str] = set()
        self._poll_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._subscribers: list[tuple[str, asyncio.Queue]] = []
        self._pumps: dict[str, asyncio.Task] = {}
        self.username: str | None = None
        # Set while running; survives a reload that keeps the same token.
        self._running = False
        self._token_in_use: str | None = None
        self._last_message_at: float | None = None

    # -- lifecycle -------------------------------------------------------------

    @property
    def token(self) -> str:
        """The effective bot token: stored setting, else TELEGRAM_BOT_TOKEN."""
        if self.settings is not None:
            return self.settings.telegram_token()
        return (self.config.telegram_bot_token or "").strip()

    @property
    def allowed_user_ids(self) -> tuple[int, ...]:
        if self.settings is not None:
            return self.settings.telegram_allowed_user_ids()
        return tuple(self.config.telegram_allowed_user_ids)

    @property
    def enabled(self) -> bool:
        """The channel runs only with a bot token; it never fails startup without one."""
        return bool(self.token)

    @property
    def application(self) -> Application:
        if self._application is None:
            self._application = self._build_application()
        return self._application

    def _build_application(self) -> Application:
        # No post_init: PTB only runs it from run_polling(), and this channel
        # drives the Application itself (start() calls _post_init directly).
        # No PTB rate limiter either: AIORateLimiter needs PTB's rate-limiter
        # extra, and streaming edits are already throttled here.
        application = ApplicationBuilder().token(self.token).build()
        self._register_handlers(application)
        return application

    @property
    def bot(self):
        return self.application.bot

    def monotonic(self) -> float:
        """The clock throttling uses (tests replace ``time`` in this module)."""
        return time.monotonic()

    async def start(self) -> None:
        if not self.enabled:
            logger.info("telegram channel disabled: TELEGRAM_BOT_TOKEN not set")
            return
        self._loop = asyncio.get_running_loop()
        if not self.allowed_user_ids:
            logger.warning("telegram channel has no TELEGRAM_ALLOWED_USER_IDS: every user will be ignored")
        for thread_id in (HOME_SESSION_ID, *self._bound_thread_ids()):
            await self._subscribe(thread_id)
        # The control plane may have died mid-turn; finish those turns before
        # their messages go out, so a finished turn is not reported as failed.
        self._spawn(self._settle_orphaned_turns())
        app = self.application
        logger.info("telegram channel starting (allowed user ids: %s)",
                    ", ".join(map(str, self.allowed_user_ids)) or "none")
        try:
            await app.initialize()
            await app.start()
            await self._post_init(app)
        except Exception:
            logger.exception("telegram channel failed to start; the control plane keeps running")
            try:
                await app.shutdown()
            except Exception:
                pass
            return
        self._stop_event = asyncio.Event()
        self._poll_task = asyncio.create_task(self._poll())
        self._watch_task = asyncio.create_task(self._watch_turns())
        self._running = True
        self._token_in_use = self.token
        logger.info("telegram channel polling as @%s", self.username or "?")

    async def reload(self) -> None:
        """Apply changed settings: restart only when the bot token changed.

        A token change needs a new ``Application`` (PTB binds the token to
        its Bot); everything else — the whitelist — is read on every update.
        Keeping the process (and the subscriptions) alive means a settings
        save never drops a running turn.
        """
        token = self.token
        if token == self._token_in_use and (self._running or not token):
            logger.info("telegram settings reloaded (whitelist: %s)",
                        ", ".join(map(str, self.allowed_user_ids)) or "none")
            return
        if self._running:
            await self.stop()
        self._application = None
        self._token_in_use = token
        self.username = None
        if token:
            await self.start()
        else:
            logger.info("telegram channel disabled: no bot token configured")

    def status(self) -> dict:
        """What the settings panel shows: whether the bot is live and as whom."""
        return {
            "enabled": self.enabled,
            "running": self._running,
            "username": self.username,
            "allowed_user_ids": list(self.allowed_user_ids),
            "last_message_at": self._last_message_at,
        }

    async def check(self, token: str | None = None) -> dict:
        """Ask Telegram who a token belongs to (getMe); never stores it."""
        from telegram import Bot

        token = (token or self.token).strip()
        if not token:
            return {"ok": False, "error": "no bot token configured"}
        try:
            async with Bot(token=token) as bot:
                me = await bot.get_me()
        except Exception as exc:  # TelegramError, network, bad token
            return {"ok": False, "error": str(exc) or type(exc).__name__}
        return {"ok": True, "username": me.username, "id": me.id}

    async def stop(self) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
            await asyncio.gather(self._watch_task, return_exceptions=True)
            self._watch_task = None
        if self._stop_event is not None:
            self._stop_event.set()  # lets the poll loop end by itself
        if self._poll_task is not None:
            # Bounded wait: PTB's updater.stop() may sit on a long-poll request.
            try:
                await asyncio.wait_for(asyncio.shield(self._poll_task), timeout=POLL_STOP_SECONDS)
            except BaseException:  # timeout or a failure inside the poll loop
                self._poll_task.cancel()
                await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        if self._application is not None and self.enabled:
            # Idempotent; also covers a poll loop that was cancelled mid-poll.
            try:
                await self._application.updater.stop()
            except Exception:
                logger.debug("telegram updater stop failed", exc_info=True)
        for pump in self._pumps.values():
            pump.cancel()
        await asyncio.gather(*self._pumps.values(), return_exceptions=True)
        self._pumps.clear()
        for thread_id, queue in self._subscribers:
            await self.bus.unsubscribe(thread_id, queue)
        self._subscribers.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for task in self._typing.values():
            task.cancel()
        await asyncio.gather(*self._typing.values(), return_exceptions=True)
        self._typing.clear()
        app = self._application
        if app is not None and self.enabled:
            try:
                await app.stop()
                await app.shutdown()
            except Exception:
                logger.warning("telegram channel shutdown failed", exc_info=True)
        self._running = False

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _post_init(self, application: Application) -> None:
        """After initialize(): remember the bot name and register the command menu."""
        # ExtBot answers username/id from the get_me() it already did.
        self.username = application.bot.username
        commands = [
            BotCommand("new", "Create a thread"),
            BotCommand("threads", "List recent threads"),
            BotCommand("switch", "Make a thread current"),
            BotCommand("home", "Leave the current thread / ask home"),
            BotCommand("status", "Current thread status"),
            BotCommand("cancel", "Cancel the running turn"),
            BotCommand("archive", "Archive the current thread"),
            BotCommand("clear", "New home agent session"),
            BotCommand("help", "Commands"),
        ]
        try:
            # Default scope only: set_my_commands replaces the whole menu, and a
            # private-chat scope is not reliably returned by get_my_commands, so
            # merging would need the previous menu — not worth it (the token may
            # even be shared with another bot).
            await self.call(lambda: application.bot.set_my_commands(commands=commands))
        except TelegramError:
            logger.warning("telegram: could not register the command menu", exc_info=True)

    async def _poll(self) -> None:
        """Long polling with backoff: the channel never takes the plane down."""
        app = self.application
        assert self._stop_event is not None
        updater = app.updater
        assert updater is not None
        delay = 1.0
        while not self._stop_event.is_set():
            try:
                await updater.start_polling(drop_pending_updates=True,
                                            allowed_updates=["message"])
                delay = 1.0
                await self._stop_event.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("telegram polling failed; retrying in %.0fs", delay, exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
        try:
            await updater.stop()
        except Exception:
            logger.debug("telegram updater stop failed", exc_info=True)

    # -- Bot API calls -------------------------------------------------------------

    async def call(self, factory: Callable[[], Awaitable], *, attempts: int = BOT_API_ATTEMPTS):
        """Run one Bot API call, retrying transient failures and 429s."""
        for attempt in range(1, attempts + 1):
            try:
                return await factory()
            except RetryAfter as exc:
                if attempt >= attempts:
                    raise
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except TelegramError as exc:
                # BadRequest/Forbidden are final; only network trouble retries.
                if attempt >= attempts or isinstance(exc, (BadRequest, Forbidden)):
                    raise
                await asyncio.sleep(BOT_API_RETRY_DELAY_SECONDS * attempt)
        raise AssertionError("unreachable")

    @staticmethod
    def reply_parameters(reply_to: int | None):
        return {"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None

    async def send_text(self, chat_id: int, text: str, *, reply_to: int | None = None) -> None:
        """Send plain text, split at Telegram's limit."""
        for i, part in enumerate(split_message(text)):
            try:
                await self.call(lambda: self.bot.send_message(
                    chat_id=chat_id, text=to_html(part), parse_mode="HTML",
                    reply_parameters=self.reply_parameters(reply_to if i == 0 else None),
                    disable_web_page_preview=True,
                ))
            except TelegramError:
                logger.warning("telegram: send to %s failed", chat_id, exc_info=True)
                return

    async def react(self, chat_id: int, message_id: int | None, emoji: str) -> None:
        """Best-effort reaction on the user's message (a quiet "done" signal)."""
        if message_id is None:
            return
        try:
            await self.call(lambda: self.bot.set_message_reaction(
                chat_id=chat_id, message_id=message_id, reaction=[ReactionTypeEmoji(emoji)]))
        except TelegramError:
            logger.debug("telegram: reaction failed", exc_info=True)

    def _typing_start(self, chat_id: int) -> None:
        if chat_id in self._typing:
            return

        async def loop() -> None:
            try:
                while True:
                    try:
                        await self.call(lambda: self.bot.send_chat_action(chat_id=chat_id,
                                                                          action=ChatAction.TYPING))
                    except TelegramError:
                        pass
                    await asyncio.sleep(TYPING_REFRESH_SECONDS)
            except asyncio.CancelledError:
                pass

        self._typing[chat_id] = asyncio.create_task(loop())

    def _typing_stop(self, chat_id: int) -> None:
        task = self._typing.pop(chat_id, None)
        if task is not None:
            task.cancel()

    # -- notify hook -----------------------------------------------------------------

    async def notify(self, chat_id: int | None, text: str) -> None:
        """Home agent callback slot: scheduled results and [system] summaries.

        ``chat_id`` is the chat a scheduled job belongs to: that result is the
        chat's own message, so it is always delivered, even while the chat is
        watching a thread — dropping it here loses the job's only report.

        None is a broadcast: every chat that is on the home agent (at least
        one of its topics bound to no thread), plus allowed users who have
        never talked to the bot. A chat with no topic on the home agent
        already receives its threads' own output, so a broadcast is not mixed
        into it; a chat that does have a home topic gets it, even when
        another of its topics watches a thread.
        """
        if not text.strip():
            return
        if chat_id is not None:
            targets = [chat_id]
        else:
            bindings = self._bindings()
            home_chats = {cid for cid, topic in bindings
                          if self.current_thread_id(cid, topic) is None}
            watching = {cid for cid, _topic in bindings} - home_chats
            targets = [uid for uid in self.allowed_user_ids if uid not in watching]
            for cid, _topic in bindings:
                if cid in home_chats and cid not in targets:
                    targets.append(cid)
        for target in targets:
            await self.send_text(target, text)

    # -- bindings --------------------------------------------------------------------

    def _bindings(self) -> list[tuple[int, int | None]]:
        return self.store.list_telegram_bindings()

    def _bound_thread_ids(self) -> list[str]:
        return [tid for tid in self.store.list_telegram_thread_ids() if tid]

    def get_binding(self, chat_id: int, topic_id: int | None) -> dict:
        return self.store.get_telegram_binding(chat_id, topic_id) or {
            "chat_id": str(chat_id), "topic_id": None if topic_id is None else str(topic_id),
            "current_thread_id": None,
        }

    def current_thread_id(self, chat_id: int, topic_id: int | None) -> str | None:
        """The chat's current thread, unless it was archived (e.g. from the web)."""
        thread_id = self.get_binding(chat_id, topic_id)["current_thread_id"]
        if not thread_id:
            return None
        thread = self.store.get_thread(thread_id)
        if thread is None or thread["archived_at"] is not None:
            self.set_current(chat_id, topic_id, None)
            return None
        return thread_id

    def set_current(self, chat_id: int, topic_id: int | None, thread_id: str | None) -> None:
        self.store.set_telegram_binding(chat_id, topic_id, thread_id)
        if thread_id and self._loop is not None:
            # Subscriptions must be created on the control plane's loop.
            asyncio.run_coroutine_threadsafe(self._subscribe(thread_id), self._loop)

    # -- event fan-out -----------------------------------------------------------------

    async def _watch_turns(self) -> None:
        """Adopt turns that started outside the channel (e.g. from the web UI)."""
        while True:
            await asyncio.sleep(TURN_WATCH_SECONDS)
            try:
                for chat_id, topic in self._bindings():
                    thread_id = self.current_thread_id(chat_id, topic)
                    if thread_id is None or thread_id in self._adopted:
                        continue
                    thread = self.store.get_thread(thread_id) or {}
                    if thread.get("current_turn_id"):
                        self._adopted.add(thread_id)
                        await self._subscribe(thread_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("telegram: turn watch failed", exc_info=True)

    async def _settle_orphaned_turns(self) -> None:
        """Run the startup sweep for the bound threads before their messages.

        An in-sandbox turn survives a control-plane restart, but nothing here
        observes it any more. The HTTP API's startup sweep publishes its real
        outcome; without it the turn's next message is the only thing that
        looks at it, and its first frame then reads as a stream failure.
        """
        try:
            await self.threads.sweep_interrupted_turns()
        except Exception:
            logger.warning("telegram: settling orphaned turns failed", exc_info=True)

    async def _subscribe(self, thread_id: str) -> None:
        if any(tid == thread_id for tid, _ in self._subscribers):
            return
        queue = await self.bus.subscribe(thread_id)
        self._subscribers.append((thread_id, queue))
        self._pumps[thread_id] = asyncio.create_task(self._pump(thread_id, queue))

    def _targets(self, thread_id: str) -> list[tuple[int, int | None]]:
        return [(cid, topic) for cid, topic in self._bindings()
                if self.store.get_telegram_binding(cid, topic)["current_thread_id"] == thread_id]

    async def _pump(self, thread_id: str, queue: asyncio.Queue) -> None:
        """Route a thread's live events to every chat that currently shows it."""
        while True:
            event = await queue.get()
            try:
                for chat_id, topic in self._targets(thread_id):
                    await self._on_event(chat_id, thread_id, event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("telegram: event handling failed for %s", thread_id, exc_info=True)

    def _stream(self, chat_id: int, thread_id: str, *, create: bool, reply_to: int | None = None):
        key = (chat_id, thread_id)
        stream = self._streams.get(key)
        if stream is None and create:
            stream = self._streams[key] = TurnStream(self, chat_id, thread_id, reply_to)
        elif stream is not None and reply_to is not None:
            # The turn's first event can create the stream before the sender
            # knows which message it answers: it is still that message.
            stream.reply_to = reply_to
        return stream

    async def _on_event(self, chat_id: int, thread_id: str, event: dict) -> None:
        etype = event.get("type")
        payload = event.get("payload") or {}
        if etype == "user.message":
            stream = self._stream(chat_id, thread_id, create=True)
            assert stream is not None
            stream.view.started = self.monotonic()  # a queued turn starts counting here
            self._typing_start(chat_id)
            return
        if etype == "chunk":
            stream = self._stream(chat_id, thread_id, create=True)
            assert stream is not None
            stream.add_chunk(str(payload.get("content") or ""))
            await stream.tick()
            return
        if etype == "tool":
            line = _tool_line(payload)
            stream = self._stream(chat_id, thread_id, create=True) if line else self._streams.get((chat_id, thread_id))
            if stream is not None and line:
                stream.add_progress(line)
                await stream.tick()
            return
        if etype == "assistant.message":
            # Final text: thread turns publish it after turn.complete, home
            # turns after its own terminal event; finish waits for both.
            stream = self._stream(chat_id, thread_id, create=False)
            if stream is not None:
                stream.add_chunk(str(payload.get("content") or ""))
            return
        if etype in TURN_ERRORS:
            stream = self._stream(chat_id, thread_id, create=False)
            if stream is None:
                return
            error = TURN_ERRORS[etype]
            if etype == "turn.error":
                error = str(payload.get("error") or "turn failed")
            elif etype == "turn.cancelled":
                error = None
            self._typing_stop(chat_id)
            await self._finish_stream(stream, error=error)
            if etype == "turn.complete":
                # Finalized: the next turn gets a fresh placeholder.
                self._streams.pop((chat_id, thread_id), None)
            return
        if etype == "thread.archived":
            stream = self._streams.pop((chat_id, thread_id), None)
            if stream is not None:
                await stream.finish()

    async def _finish_stream(self, stream: TurnStream, *, error: str | None) -> None:
        """Finish after the terminal event; the final text may still be in flight.

        Threads publish ``assistant.message`` right after ``turn.complete``,
        the home agent after its terminal event too; a completed turn with no
        visible text yet therefore waits briefly for that event, which
        ``finish`` then picks up from the stream's buffer.
        """
        if stream.closed:
            return
        if error is None and not stream.view.text:
            await asyncio.sleep(ASSISTANT_WAIT_SECONDS)
        await stream.finish(error=error)
        if error is not None:
            # A failed turn's stream cannot be reused (finish() closed it).
            for key, candidate in list(self._streams.items()):
                if candidate is stream:
                    self._streams.pop(key, None)

    # -- updates ---------------------------------------------------------------------

    def _register_handlers(self, app: Application) -> None:
        app.add_handler(MessageHandler(filters.COMMAND, self._on_command), group=-1)
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._on_text))
        app.add_error_handler(self._on_error)

    def _authorized(self, update: Update) -> bool:
        user = update.effective_user
        allowed = self.allowed_user_ids
        if user is None or not allowed:
            return False
        if user.id in allowed:
            return True
        logger.info("telegram: ignoring user %s (@%s)", user.id, user.username or "-")
        return False

    @staticmethod
    def _ids(update: Update) -> tuple[int, int | None]:
        message = update.effective_message
        assert message is not None and update.effective_chat is not None
        topic = getattr(message, "message_thread_id", None)
        is_topic = getattr(message, "is_topic_message", False)
        return update.effective_chat.id, topic if is_topic else None

    async def _on_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Every ``/…`` message: a command, or text for the thread/home routing.

        Unknown ``/words`` are messages too (a path, a pasted snippet): they go
        where any other message goes instead of failing with "unknown command".
        """
        if not self._authorized(update):
            raise ApplicationHandlerStop  # ignore silently; no other handler may answer
        self._last_message_at = time.time()
        message = update.effective_message
        command = parse_command(message.text or "") if message else None
        chat_id, topic = self._ids(update)
        if command is not None and command.name in ALL_COMMANDS:
            self._spawn(self._handle(update, chat_id, topic, command))
            return
        await self._handle_message(chat_id, topic, message.text or "", message.message_id)

    async def _on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            raise ApplicationHandlerStop
        self._last_message_at = time.time()
        chat_id, topic = self._ids(update)
        message = update.effective_message
        await self._handle_message(chat_id, topic, message.text or "", message.message_id)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("telegram: unhandled update error", exc_info=context.error)
        if isinstance(update, Update):
            message = update.effective_message
            if message is not None and self._authorized(update):
                await self.send_text(message.chat_id, "Internal error while handling that message.")

    # -- routing ---------------------------------------------------------------------

    async def _handle(self, update: Update, chat_id: int, topic: int | None, command: Command) -> None:
        reply_to = update.effective_message.message_id if update.effective_message else None
        name, args = command.name, command.args
        if name in ("start", "help"):
            await self.send_text(chat_id, HELP_TEXT, reply_to=reply_to)
            return
        if name in HOME_COMMANDS:
            await self._home_command(chat_id, topic, name, args, reply_to)
            return
        if name == "new":
            await self._new(chat_id, topic, args, reply_to)
            return
        if name == "threads":
            await self.send_text(chat_id, self._threads_text(chat_id, topic), reply_to=reply_to)
            return
        if name == "switch":
            await self._switch(chat_id, topic, args, reply_to)
            return
        if name == "status":
            await self.send_text(chat_id, self._status_text(chat_id, topic), reply_to=reply_to)
            return
        if name == "cancel":
            await self._cancel(chat_id, topic, reply_to)
            return
        if name == "archive":
            await self._archive(chat_id, topic, reply_to)
            return

    async def _handle_message(self, chat_id: int, topic: int | None, text: str, message_id: int) -> None:
        """Steps 2-4 of the routing order: /home, current thread, else home agent."""
        command = parse_command(text)
        current = self.current_thread_id(chat_id, topic)
        # The home agent owns routing for /home, /clear and the no-thread case;
        # with a current thread its /clear resets home without touching the thread.
        reset = command is not None and command.name in HOME_COMMANDS and command.name != "home"
        home_first = command is not None and command.name == "home"
        if current and not reset and not home_first:
            await self._send_to_thread(chat_id, topic, current, text, message_id)
            return
        self._typing_start(chat_id)
        self._stream(chat_id, HOME_SESSION_ID, create=True, reply_to=message_id)
        try:
            result = await self.home.handle_chat_message(text, current)
        except Exception as exc:
            logger.warning("telegram: home routing failed", exc_info=True)
            self._typing_stop(chat_id)
            stream = self._streams.pop((chat_id, HOME_SESSION_ID), None)
            if stream is not None:
                await stream.finish(error=str(exc) or type(exc).__name__)
            return
        finally:
            self._typing_stop(chat_id)
        new_current = result.get("current_thread_id")
        if new_current != current:
            self.set_current(chat_id, topic, new_current)
        if result.get("target") == "thread" and result.get("thread_id"):
            # handle_chat_message started the turn itself; the events stream in.
            self._typing_start(chat_id)
            return
        stream = self._streams.pop((chat_id, HOME_SESSION_ID), None)
        reply = (result.get("reply") or "").strip()
        if stream is not None:
            await stream.finish(reply or None)
        elif reply:
            await self.send_text(chat_id, reply, reply_to=message_id)
        if new_current and new_current != current:
            await self.send_text(chat_id, f"→ Now on thread {new_current}.", reply_to=message_id)

    async def _send_to_thread(self, chat_id: int, topic: int | None, thread_id: str,
                              text: str, message_id: int) -> None:
        try:
            await self.threads.send(thread_id, text)
        except (KeyError, ValueError, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and "busy" in str(exc):
                # Queue it behind the running turn instead of dropping it.
                self._spawn(self._send_when_idle(chat_id, thread_id, text))
                await self.send_text(chat_id, "⏳ Thread is busy; your message is queued behind the current turn.",
                                     reply_to=message_id)
                return
            await self.send_text(chat_id, f"Cannot send to {thread_id}: {exc}", reply_to=message_id)
            return
        self._stream(chat_id, thread_id, create=True, reply_to=message_id)
        self._typing_start(chat_id)

    async def _send_when_idle(self, chat_id: int, thread_id: str, text: str) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                await self.threads.send(thread_id, text)
                return
            except RuntimeError:
                continue
            except (KeyError, ValueError):
                await self.send_text(chat_id, f"Cannot send to {thread_id} any more.")
                return

    # -- commands ----------------------------------------------------------------------

    async def _home_command(self, chat_id: int, topic: int | None, name: str, args: str,
                            reply_to: int | None) -> None:
        current = self.current_thread_id(chat_id, topic)
        if name == "home" and not args:
            self.set_current(chat_id, topic, None)
            await self.send_text(chat_id, "🏠 Home agent. Your next message goes to it.",
                                 reply_to=reply_to)
            return
        self._typing_start(chat_id)
        try:
            result = await self.home.handle_chat_message(args if name == "home" else f"/{name} {args}".strip(),
                                                         current)
        except Exception as exc:
            logger.warning("telegram: home command failed", exc_info=True)
            await self.send_text(chat_id, f"❌ {exc}", reply_to=reply_to)
            return
        finally:
            self._typing_stop(chat_id)
        new_current = result.get("current_thread_id")
        if new_current != current:
            self.set_current(chat_id, topic, new_current)
        if name == "home":
            await self.send_text(chat_id, (result.get("reply") or "").strip() or "(empty reply)",
                                 reply_to=reply_to)
        else:
            await self.send_text(chat_id, (result.get("reply") or "").strip() or "New session started.",
                                 reply_to=reply_to)

    async def _new(self, chat_id: int, topic: int | None, title: str, reply_to: int | None) -> None:
        thread = self.threads.create_thread(title=title.strip() or "New thread", origin="telegram")
        self.set_current(chat_id, topic, thread["id"])
        await self.send_text(chat_id, f"🆕 {thread['id']} — {thread['title']}\nSend a message to start it.",
                             reply_to=reply_to)

    def _threads_text(self, chat_id: int, topic: int | None) -> str:
        current = self.current_thread_id(chat_id, topic)
        items, total = self.threads.list_threads(limit=10)
        if not items:
            return "No threads yet. /new creates one, or just ask the home agent to do something."
        lines = [f"Threads ({len(items)} of {total}):"]
        for thread in items:
            mark = "▶️ " if thread["id"] == current else ""
            state = thread["agent_state"] if thread["agent_state"] != "idle" else thread["sandbox_state"]
            lines.append(f"{mark}{thread['id']} · {thread['title']} · {state} · {_age(thread['last_active_at'])}")
        # (Plain separators only: the HTML parse mode escapes "<", ">" and "&".)
        lines.append("/switch <id or prefix> to continue one.")
        return "\n".join(lines)

    async def _switch(self, chat_id: int, topic: int | None, ref: str, reply_to: int | None) -> None:
        ref = ref.strip()
        if not ref:
            await self.send_text(chat_id, "Usage: /switch <id or prefix>", reply_to=reply_to)
            return
        thread = self.store.get_thread(ref)
        if thread is None:
            items, _ = self.threads.list_threads(include_archived=True, limit=100_000)
            matches = [t for t in items if t["id"].startswith(ref) or t["id"].removeprefix("t-").startswith(ref)]
            if not matches:
                await self.send_text(chat_id, f"No thread matches {ref!r}. /threads lists them.",
                                     reply_to=reply_to)
                return
            if len(matches) > 1:
                await self.send_text(chat_id,
                                     "Ambiguous prefix: " + ", ".join(t["id"] for t in matches[:5]),
                                     reply_to=reply_to)
                return
            thread = matches[0]
        if thread["archived_at"] is not None:
            await self.send_text(chat_id, f"{thread['id']} is archived; start a new thread.",
                                 reply_to=reply_to)
            return
        self.set_current(chat_id, topic, thread["id"])
        await self.send_text(chat_id, f"▶️ {thread['id']} — {thread['title']}\nYour next message goes to it.",
                             reply_to=reply_to)

    def _status_text(self, chat_id: int, topic: int | None) -> str:
        current = self.current_thread_id(chat_id, topic)
        if current is None:
            view = self.home.as_thread()
            busy = view["agent_state"] == "running"
            lines = ["🏠 Home agent (no current thread)."]
            if busy:
                lines.append("A home turn is running (/cancel stops it, /clear starts a new session).")
            lines.append(f"Last activity: {_age(view.get('last_active_at'))}")
            return "\n".join(lines)
        thread = self.store.get_thread(current) or {}
        turn_id = thread.get("current_turn_id")
        lines = [
            f"▶️ {thread['id']} — {thread['title']}",
            f"Project: {thread.get('project_name') or '-'} · Branch: {thread.get('branch') or '-'}",
            f"Sandbox: {thread.get('sandbox_state')} · Agent: {thread.get('agent_state')}",
            f"Last activity: {_age(thread.get('last_active_at'))}",
        ]
        if turn_id:
            started = self.store.turn_started_at(current, turn_id) or thread.get("last_active_at")
            lines.append(f"Turn {turn_id}: running for {_elapsed(time.time() - (started or time.time()))}")
            tools = [e for e in self.store.get_events(current, types=("tool",)) if e["turn_id"] == turn_id]
            if tools:
                name = (tools[-1]["payload"] or {}).get("tool_name")
                lines.append(f"Last tool: {name} ({len(tools)} call(s) this turn)")
        else:
            last = self.store.latest_event(current, "assistant.message")
            if last is not None:
                preview = str((last["payload"] or {}).get("content") or "").strip().replace("\n", " ")
                lines.append("Last reply: " + (preview[:300] + "…" if len(preview) > 300 else preview or "-"))
        return "\n".join(lines)

    async def _cancel(self, chat_id: int, topic: int | None, reply_to: int | None) -> None:
        current = self.current_thread_id(chat_id, topic)
        if current is None:
            if self.home.current_turn_id is None:
                await self.send_text(chat_id, "Nothing to cancel.", reply_to=reply_to)
                return
            await self._run_action(chat_id, self.home.cancel(), "Cancelled the home agent turn.")
            return
        thread = self.store.get_thread(current) or {}
        if thread.get("agent_state") == "idle" and not thread.get("current_turn_id"):
            await self.send_text(chat_id, f"{current} has no running turn.", reply_to=reply_to)
            return
        await self.send_text(chat_id, f"Cancelling the turn on {current}…", reply_to=reply_to)
        await self._run_action(chat_id, self.threads.cancel(current), f"Cancelled the turn on {current}.")

    async def _archive(self, chat_id: int, topic: int | None, reply_to: int | None) -> None:
        current = self.current_thread_id(chat_id, topic)
        if current is None:
            await self.send_text(chat_id, "No current thread to archive.", reply_to=reply_to)
            return
        self.set_current(chat_id, topic, None)
        await self.send_text(chat_id, f"Archiving {current} (the sandbox is killed, memory is consolidated)…",
                             reply_to=reply_to)
        await self._run_action(chat_id, self.threads.archive(current),
                               f"📦 {current} archived. You are back on the home agent.")

    async def _run_action(self, chat_id: int, action: Awaitable, done_text: str) -> None:
        """Run a slow ThreadService/home action and report its outcome in the chat."""
        try:
            await action
        except Exception as exc:
            logger.warning("telegram: action failed", exc_info=True)
            await self.send_text(chat_id, f"❌ {exc}")
            return
        await self.send_text(chat_id, done_text)
