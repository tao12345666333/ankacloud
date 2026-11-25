"""Telegram channel (§3.6): routing, commands, bindings, whitelist, streaming.

Everything runs against fakes: ``FakeBot`` records Bot API calls, and the
``Application``/``Updater`` are built by :class:`_FakeApplicationFactory`, so
no test reaches the Telegram network. Updates are fed through PTB's real
handler pipeline (``Application.process_update``), so command parsing,
filters and the whitelist gate are the production code paths.
"""

import asyncio
import json

import pytest
from telegram import Bot, Chat, Message, MessageEntity, Update, User

import ankacloud.channels.telegram as telegram_mod
from ankacloud.channels.telegram import (
    MAX_MESSAGE_CHARS,
    TelegramChannel,
    TurnStream,
    parse_command,
    split_message,
    to_html,
    utf16_len,
)
from ankacloud.config import Config
from ankacloud.events import EventBus
from ankacloud.threads import ThreadService

from conftest import FakeRunner

ALLOWED = 123456789
STRANGER = 999


# -- fakes ---------------------------------------------------------------------


class FakeBot(Bot):
    """Bot whose API calls never leave the process."""

    def __init__(self, username: str = "anka_test_bot", fail: set[str] | None = None):
        super().__init__(token="123456:TEST")
        # PTB's TelegramObject only accepts private attributes after init.
        self._bot_user = User(1, username, True, username=username)
        self._calls: list[tuple[str, dict]] = []
        self._next_id = 100
        self._fail = set(fail or ())
        self._sent: list[dict] = []

    @property
    def calls(self) -> list[tuple[str, dict]]:
        return self._calls

    @property
    def sent(self) -> list[dict]:
        return self._sent

    def _record(self, name: str, kwargs: dict) -> Message | None:
        self._calls.append((name, kwargs))
        if name in self._fail:
            from telegram.error import BadRequest, Forbidden

            raise (Forbidden("bot was blocked by the user") if name == "send_message"
                   else BadRequest("message to edit not found"))
        if name in ("send_message", "edit_message_text"):
            self._next_id += 1
            message = Message(self._next_id, None, chat=Chat(kwargs["chat_id"], Chat.PRIVATE),
                              text=kwargs["text"])
            self._sent.append(kwargs)
            return message
        return True

    async def send_message(self, *args, **kwargs):
        return self._record("send_message", kwargs)

    async def edit_message_text(self, *args, **kwargs):
        return self._record("edit_message_text", kwargs)

    async def send_chat_action(self, *args, **kwargs):
        return self._record("send_chat_action", kwargs)

    async def set_message_reaction(self, *args, **kwargs):
        return self._record("set_message_reaction", kwargs)

    async def set_my_commands(self, *args, **kwargs):
        return self._record("set_my_commands", kwargs)

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    # -- helpers for assertions

    def texts(self) -> list[str]:
        return [c["text"] for c in self.sent]

    def of(self, name: str) -> list[dict]:
        return [kwargs for call, kwargs in self.calls if call == name]


class FakeUpdater:
    """Updater double: Application.initialize/start call initialize()/start() on it."""

    def __init__(self) -> None:
        self.running = False
        self.polling = False

    async def initialize(self):
        pass

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False
        self.polling = False

    async def start_polling(self, **kwargs):
        self.polling = True

    async def shutdown(self):
        pass


class FakeApplication:
    def __init__(self, bot: FakeBot) -> None:
        from telegram.ext import ApplicationBuilder

        # The real Application: handler registration, filtering and dispatch
        # are what these tests need to exercise.
        self._real = ApplicationBuilder().bot(bot).build()
        self._updater = FakeUpdater()
        self._real.updater = self._updater

    def __getattr__(self, name):
        return getattr(self._real, name)

    @property
    def updater(self):
        # The fake replaces PTB's Updater (whose start_polling would hit the network).
        return self._updater

    @property
    def bot(self):
        return self._real.bot

    async def initialize(self):
        await self._real.initialize()

    async def start(self):
        await self._real.start()

    async def stop(self):
        # Tests also stop applications that were never started (command-only tests).
        if self._real.running:
            await self._real.stop()

    async def shutdown(self):
        await self._real.shutdown()

    async def process_update(self, update):
        await self._real.process_update(update)


class FakeHome:
    """HomeAgentService double: records what routing sent it."""

    def __init__(self, reply: str = "hello from home", creates: list[str] | None = None,
                 sent_to_threads: list[tuple[str, str]] | None = None):
        self.reply = reply
        self.creates = creates or []  # thread ids "created" by create_thread
        self.calls: list[tuple[str, str | None]] = []
        self.sent_to_threads = sent_to_threads
        self.current_turn_id = None
        self.cancelled = 0

    def as_thread(self) -> dict:
        return {"id": "home", "agent_state": "idle", "last_active_at": 0.0}

    async def handle_chat_message(self, text: str, current_thread_id: str | None) -> dict:
        from ankacloud.home.agent import is_home_reset_command, route_message

        self.calls.append((text, current_thread_id))
        if is_home_reset_command(text):
            return {"target": "home", "thread_id": None, "reply": "New session started.",
                    "current_thread_id": current_thread_id}
        route = route_message(text, current_thread_id)
        if route.target == "thread":
            if self.sent_to_threads is not None:
                self.sent_to_threads.append((route.thread_id, route.text))
            return {"target": "thread", "thread_id": route.thread_id, "reply": None,
                    "current_thread_id": route.thread_id}
        current = None if route.clear_current else current_thread_id
        if not route.text:
            return {"target": "home", "thread_id": None, "reply": None, "current_thread_id": current}
        if self.creates:
            current = self.creates[-1]
        return {"target": "home", "thread_id": None, "reply": self.reply, "current_thread_id": current}

    async def cancel(self) -> None:
        self.cancelled += 1


# -- fixtures ------------------------------------------------------------------


@pytest.fixture
def tg_config(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", f"{ALLOWED}, 42")
    monkeypatch.setenv("TELEGRAM_STREAM_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("TELEGRAM_STREAM_MIN_CHARS", "5")
    return Config()


def make_channel(tg_config, store, home=None, bot=None) -> tuple[TelegramChannel, FakeBot]:
    runner = FakeRunner(store=store)
    threads = ThreadService(tg_config, store, EventBus(store), runner)
    threads.runner = runner
    bot = bot or FakeBot()
    channel = TelegramChannel(tg_config, store, threads, threads.bus, home or FakeHome())
    # The fake application must exist before handlers are registered, so the
    # channel registers them on it exactly as it would on the real one; its
    # event loop stands in for the running one.
    channel._application = FakeApplication(bot)
    channel._register_handlers(channel._application)
    try:
        channel._loop = asyncio.get_running_loop()
    except RuntimeError:  # built outside a test body; start() sets it
        pass
    return channel, bot


def make_update(text: str, *, user_id: int = ALLOWED, message_id: int = 7, chat_id: int = ALLOWED) -> Update:
    """A private text message as Telegram delivers it (entities included)."""
    chat = Chat(chat_id, Chat.PRIVATE)
    message = Message(message_id, None, chat=chat, from_user=User(user_id, "user", False),
                      text=text)
    if text.startswith("/"):
        end = text.find(" ")
        entity = MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text) if end < 0 else end)
        message = Message(message_id, None, chat=chat, from_user=User(user_id, "user", False),
                          text=text, entities=(entity,))
    return Update(1, message=message)


async def start_offline(channel: TelegramChannel) -> None:
    """Initialise the application without long polling (command-only tests)."""
    channel._loop = asyncio.get_running_loop()
    await channel.application.initialize()
    await channel.application.start()
    # Thread turns started here are plain asyncio tasks, which the event loop
    # only weak-references: keep them alive until settle() sees them finish.
    keep_alive = getattr(channel, "_test_turn_tasks", None)
    if keep_alive is None:
        keep_alive = channel._test_turn_tasks = set()
        original = channel.threads.send

        async def send(thread_id, text):
            result = await original(thread_id, text)
            task = channel.threads._turn_tasks.get(thread_id)
            if task is not None:
                keep_alive.add(task)
                task.add_done_callback(keep_alive.discard)
            return result

        channel.threads.send = send


async def feed(channel: TelegramChannel, text: str, **kwargs) -> None:
    """Deliver one message through PTB's handler pipeline (no polling)."""
    await channel.application.process_update(make_update(text, **kwargs))


async def settle(channel: TelegramChannel, timeout: float = 5.0) -> None:
    """Wait until every background handler (and the thread turns it started) is done."""
    async def done():
        while channel._tasks or any(not t.done() for t in channel.threads._turn_tasks.values()):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(done(), timeout)
    # A subscription the channel starts through the loop (set_current ->
    # run_coroutine_threadsafe) lands one loop turn later; without this the
    # test raced it and failed on CI under load.
    await asyncio.sleep(0.05)


# -- pure helpers --------------------------------------------------------------


def test_parse_command_handles_bot_mentions_and_arguments():
    assert parse_command("/switch@anka_bot t-123") == parse_command("/SWITCH t-123")
    assert parse_command("/new my title").name == "new"
    assert parse_command("/new my title").args == "my title"
    assert parse_command("/status").args == ""
    assert parse_command("hello /home") is None
    assert parse_command("/") is None
    assert parse_command("/home\u2764") is None  # emoji command, not ours


def test_split_message_respects_utf16_limit_and_prefers_newlines():
    text = ("line of text\n" * 400).strip()
    parts = split_message(text, limit=1000)
    assert len(parts) > 1
    assert all(utf16_len(p) <= 1000 for p in parts)
    assert all(p.endswith("text") for p in parts)  # cut at line breaks
    # Astral characters count as two UTF-16 units.
    assert utf16_len("😀") == 2
    assert all(utf16_len(p) <= 10 for p in split_message("😀" * 100, limit=10))
    assert split_message("short") == ["short"]
    assert split_message("") == []


def test_to_html_escapes_markup():
    assert to_html("<b>a & b</b>") == "&lt;b&gt;a &amp; b&lt;/b&gt;"


# -- streaming -----------------------------------------------------------------


class RecordingChannel:
    """Minimal channel surface TurnStream needs; the clock is the patched module clock."""

    def __init__(self, config):
        self.config = config
        self.bot = FakeBot()

    def monotonic(self) -> float:
        return telegram_mod.time.monotonic()

    def reply_parameters(self, reply_to):
        return None

    async def call(self, factory, **kwargs):
        return await factory()

    async def send_text(self, chat_id, text, *, reply_to=None):
        await self.bot.send_message(chat_id=chat_id, text=text)

    async def react(self, chat_id, message_id, emoji):
        await self.bot.set_message_reaction(chat_id=chat_id, message_id=message_id, reaction=emoji)


@pytest.fixture
def stream_clock(monkeypatch):
    """TurnStream reads time.monotonic through the channel's module clock."""
    holder = {"now": 0.0}
    monkeypatch.setattr(telegram_mod, "time", type("T", (), {
        "monotonic": staticmethod(lambda: holder["now"]),
        "time": staticmethod(lambda: holder["now"]),
    }))
    return holder


def test_stream_throttles_edits_and_finalizes(tg_config, stream_clock):
    channel = RecordingChannel(tg_config)

    async def run():
        stream = TurnStream(channel, 1, "t-1")
        stream.add_chunk("abc")  # below min_chars: no edit yet
        await stream.tick()
        assert channel.bot.of("send_message") == []
        stream.add_chunk("defg")
        await stream.tick()
        assert len(channel.bot.of("send_message")) == 1  # placeholder created
        first = channel.bot.of("send_message")[0]["text"]
        assert "abcdefg" in first and "Thinking" not in first
        stream.add_chunk("more")
        await stream.tick()  # interval has not passed
        assert channel.bot.of("edit_message_text") == []
        stream_clock["now"] = 10.0
        await stream.tick()
        assert len(channel.bot.of("edit_message_text")) == 1
        stream.add_chunk(" tail")
        await stream.finish()
        final = channel.bot.of("edit_message_text")[-1]["text"]
        assert final.endswith(" tail")
        assert len(channel.bot.of("send_message")) == 1  # one placeholder, edited in place
        assert "⏳" not in final  # the final text has no progress footer
        assert channel.bot.of("set_message_reaction")[-1]["reaction"] == telegram_mod.TURN_DONE_REACTION

    asyncio.run(run())


def test_stream_splits_long_final_text_and_reports_errors(tg_config, stream_clock):
    channel = RecordingChannel(tg_config)

    async def run():
        stream = TurnStream(channel, 1, "t-1")
        stream.add_chunk("partial")
        await stream.tick()  # the placeholder exists before the turn finishes
        long_text = ("word " * 2000).strip()
        await stream.finish(long_text)
        texts = channel.bot.texts()
        # The placeholder is edited with the first part, the rest follow as messages.
        assert len(texts) > 1
        assert len(texts) == len(channel.bot.of("edit_message_text")) + len(channel.bot.of("send_message"))
        assert all(len(t) <= MAX_MESSAGE_CHARS for t in texts)
        final_parts = channel.bot.of("edit_message_text")[-1:] + channel.bot.of("send_message")[1:]
        assert final_parts[0]["text"].startswith("word")
        assert "".join(part["text"] for part in final_parts) == long_text

        error_stream = TurnStream(channel, 1, "t-2")
        await error_stream.finish(error="sandbox exploded")
        assert channel.bot.texts()[-1].startswith("❌ sandbox exploded")
        assert channel.bot.of("set_message_reaction")[-1]["reaction"] == telegram_mod.ERROR_REACTION

    asyncio.run(run())


def test_stream_flushes_small_chunks_when_the_stream_pauses(tg_config):
    """Fewer than min_chars arriving must still reach the chat without waiting for the turn."""
    channel = RecordingChannel(tg_config)
    channel.config.telegram_stream_interval_seconds = 0.05
    channel.config.telegram_stream_min_chars = 100

    async def run():
        stream = TurnStream(channel, 1, "t-1")
        stream.add_chunk("hi")
        await stream.tick()  # below min_chars: nothing yet
        assert channel.bot.of("send_message") == []
        await asyncio.sleep(0.2)  # the stream pauses: the armed flush fires
        assert channel.bot.of("send_message")[0]["text"].startswith("hi")
        await stream.finish("hi")

    asyncio.run(run())


def test_stream_shows_tool_progress_above_the_answer(tg_config, stream_clock):
    channel = RecordingChannel(tg_config)

    async def run():
        stream = TurnStream(channel, 1, "t-1")
        stream.add_progress(telegram_mod._tool_line({"event": "call_start", "tool_name": "bash"}))
        assert telegram_mod._tool_line({"event": "call_complete", "tool_name": "bash"}) is None
        await stream.tick()
        text = channel.bot.of("send_message")[0]["text"]
        assert "⚙️ bash" in text
        stream.add_chunk("the answer")
        await stream.tick()
        text = channel.bot.of("edit_message_text")[-1]["text"]
        assert text.index("⚙️ bash") < text.index("the answer")

    asyncio.run(run())


def test_stream_retries_transient_failures_but_not_final_ones(tg_config):
    """Bot API calls retry network errors / 429s, never BadRequest or Forbidden."""
    from telegram.error import NetworkError, RetryAfter

    attempts: list[int] = []

    async def run():
        fake = make_bare_channel(tg_config)
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            attempts.append(calls["n"])
            if calls["n"] == 1:
                raise NetworkError("connection reset")
            return "ok"

        assert await fake.call(flaky) == "ok"
        assert attempts == [1, 2]

        async def rate_limited():
            calls["n"] += 1
            if calls["n"] == 2:
                raise RetryAfter(0)
            return "ok"

        assert await fake.call(rate_limited) == "ok"
        assert calls["n"] == 3

        async def bad():
            calls["n"] += 1
            raise telegram_mod.BadRequest("chat not found")

        with pytest.raises(telegram_mod.BadRequest):
            await fake.call(bad)
        assert calls["n"] == 4  # not retried (3 calls so far, then this one)

        async def blocked():
            raise telegram_mod.Forbidden("bot was blocked")

        with pytest.raises(telegram_mod.Forbidden):
            await fake.call(blocked)

    asyncio.run(run())


def test_stream_finish_falls_back_to_a_new_message_when_editing_fails(tg_config, stream_clock):
    channel = RecordingChannel(tg_config)

    async def run():
        stream = TurnStream(channel, 1, "t-1")
        stream.add_chunk("streamed text")
        await stream.tick()
        # The placeholder edit fails (e.g. message deleted by the user).
        channel.bot._fail = {"edit_message_text"}
        await stream.finish("streamed text final")
        assert channel.bot.of("send_message")[-1]["text"] == "streamed text final"

    asyncio.run(run())


def test_stream_done_event_cancelled_and_error(tg_config, stream_clock):
    channel = RecordingChannel(tg_config)

    async def run():
        cancelled = TurnStream(channel, 1, "t-c")
        cancelled.add_chunk("half an ans")
        await cancelled.tick()
        await cancelled.finish()
        assert channel.bot.of("edit_message_text")[-1]["text"] == "half an ans"

        empty = TurnStream(channel, 1, "t-e")
        await empty.finish("")
        assert channel.bot.texts()[-1] == "(empty reply)"

    asyncio.run(run())


def make_bare_channel(config) -> TelegramChannel:
    """A channel with the minimum collaborators call() needs (no bot)."""
    channel = TelegramChannel.__new__(TelegramChannel)
    channel.config = config
    return channel


# -- store bindings ------------------------------------------------------------


def test_telegram_binding_round_trip(store):
    assert store.get_telegram_binding(1, None) is None
    store.set_telegram_binding(1, None, "t-abc")
    assert store.get_telegram_binding(1, None)["current_thread_id"] == "t-abc"
    store.set_telegram_binding(1, None, None)  # /home: back to the home agent
    assert store.get_telegram_binding(1, None)["current_thread_id"] is None
    # Forum topics are separate bindings of the same chat.
    store.set_telegram_binding(1, 5, "t-topic")
    assert store.get_telegram_binding(1, 5)["current_thread_id"] == "t-topic"
    assert store.get_telegram_binding(1, None)["current_thread_id"] is None
    assert store.list_telegram_bindings() == [(1, None), (1, 5)]
    assert store.list_telegram_thread_ids() == ["t-topic"]
    # Re-setting updates in place instead of failing on the primary key.
    store.set_telegram_binding(1, 5, "t-other")
    assert store.get_telegram_binding(1, "5")["current_thread_id"] == "t-other"
    assert len(store.list_telegram_bindings()) == 2


# -- lifecycle / whitelist -----------------------------------------------------


async def test_channel_does_not_start_without_a_token(tg_config, store, monkeypatch):
    tg_config.telegram_bot_token = ""
    channel, bot = make_channel(tg_config, store)
    assert channel.enabled is False
    await channel.start()
    await channel.stop()
    assert bot.calls == []
    assert channel._poll_task is None


async def test_start_polls_and_registers_the_command_menu(tg_config, store):
    channel, bot = make_channel(tg_config, store)
    await channel.start()
    try:
        await asyncio.sleep(0.01)
        assert channel.application.updater.polling
        names = [c.command for c in bot.of("set_my_commands")[0]["commands"]]
        assert {"new", "threads", "switch", "home", "status", "cancel", "archive", "clear"} <= set(names)
        assert "commands" in bot.of("set_my_commands")[0]  # the default scope
        assert channel.username == "anka_test_bot"
    finally:
        await channel.stop()
    await asyncio.sleep(0)  # the poll task notices the stop and stops the updater
    assert channel.application.updater.polling is False


async def test_strangers_are_ignored_silently(tg_config, store):
    home = FakeHome()
    channel, bot = make_channel(tg_config, store, home)
    await channel.start()
    try:
        await feed(channel, "hello", user_id=STRANGER)
        await feed(channel, "/status", user_id=STRANGER)
        await feed(channel, "/nonsense", user_id=STRANGER)
        await settle(channel)
    finally:
        await channel.stop()
    assert bot.sent == []
    assert home.calls == []


async def test_empty_whitelist_ignores_everyone(tg_config, store):
    tg_config.telegram_allowed_user_ids = ()
    home = FakeHome()
    channel, bot = make_channel(tg_config, store, home)
    await channel.start()
    try:
        await feed(channel, "hello")
        await settle(channel)
    finally:
        await channel.stop()
    assert bot.sent == [] and home.calls == []


async def test_start_settles_turns_orphaned_by_a_restart(tg_config, store):
    """A turn running when the control plane died is invisible to the channel:
    nothing here observes it, so its next message would read as a stream
    failure. start() must settle it first (threads.sweep_interrupted_turns)."""
    store.create_thread(title="t", origin="telegram", thread_id="t-orphan01")
    store.update_thread("t-orphan01", sandbox_id="sbx-1", sandbox_state="running",
                        sandbox_api_key="key", agent_state="running",
                        current_turn_id="turn-orphan")
    home = FakeHome()
    channel, bot = make_channel(tg_config, store, home)
    channel.store.set_telegram_binding(ALLOWED, None, "t-orphan01")
    channel.threads.runner.recover_results = [{"status": "completed", "response": "finished while away"}]
    channel._loop = asyncio.get_running_loop()
    await channel.start()
    try:
        await settle(channel)
        # the orphaned turn was polled and its result published
        assert channel.threads.runner.recover_calls == ["turn-orphan"]
        assert store.get_message("t-orphan01", "turn-orphan", "assistant.message")["content"] == (
            "finished while away")
    finally:
        await channel.stop()


# -- settings (Web UI) -----------------------------------------------------------


def make_settings_channel(tg_config, store, env=None):
    from ankacloud.settings import SettingsService

    home = FakeHome()
    runner = FakeRunner(store=store)
    threads = ThreadService(tg_config, store, EventBus(store), runner)
    settings = SettingsService(store, (env or {}).get)
    channel = TelegramChannel(tg_config, store, threads, threads.bus, home, settings=settings)
    bot = FakeBot()
    channel._application = FakeApplication(bot)
    channel._register_handlers(channel._application)
    channel._loop = asyncio.get_running_loop()
    return channel, settings


async def test_a_stored_token_enables_the_channel_over_the_environment(tg_config, store):
    """The Web UI's token wins; the environment is only the fallback."""
    channel, settings = make_settings_channel(tg_config, store,
                                              {"TELEGRAM_BOT_TOKEN": "env:TOKEN"})
    assert channel.token == "env:TOKEN"
    settings.save_telegram({"bot_token": "999:STORED"})
    assert channel.token == "999:STORED" and channel.enabled


async def test_reload_restarts_only_when_the_token_changes(tg_config, store):
    """Saving the whitelist must not restart the bot (that drops a running
    turn); saving a new token must."""
    channel, settings = make_settings_channel(tg_config, store, {"TELEGRAM_BOT_TOKEN": "env:TOKEN"})
    calls = {"start": 0, "stop": 0}

    async def start():
        calls["start"] += 1

    async def stop():
        calls["stop"] += 1

    channel.start, channel.stop = start, stop
    channel._token_in_use = "env:TOKEN"
    channel._running = True

    settings.save_telegram({"allowed_user_ids": [ALLOWED]})
    await channel.reload()
    assert calls == {"start": 0, "stop": 0}

    settings.save_telegram({"bot_token": "999:NEW"})
    await channel.reload()
    assert calls == {"start": 1, "stop": 1}


async def test_status_reports_what_the_panel_shows(tg_config, store):
    channel, settings = make_settings_channel(tg_config, store,
                                              {"TELEGRAM_BOT_TOKEN": "env:TOKEN",
                                               "TELEGRAM_ALLOWED_USER_IDS": str(ALLOWED)})
    status = channel.status()
    assert status["enabled"] is True and status["running"] is False
    assert status["allowed_user_ids"] == [ALLOWED]


# -- routing -------------------------------------------------------------------


async def test_message_without_a_thread_goes_to_home(tg_config, store):
    home = FakeHome(reply="Hi, I'm home.")
    channel, bot = make_channel(tg_config, store, home)
    await channel.start()
    try:
        await feed(channel, "what's up")
        await settle(channel)
    finally:
        await channel.stop()
    assert home.calls == [("what's up", None)]
    assert "Hi, I'm home." in bot.texts()[-1]
    # Nothing created a thread, so nothing was bound.
    assert store.get_telegram_binding(ALLOWED, None) is None


async def test_thread_created_by_home_becomes_current(tg_config, store):
    thread = store.create_thread(title="t", origin="home", thread_id="t-created01")
    home = FakeHome(reply="Started it.", creates=[thread["id"]])
    channel, bot = make_channel(tg_config, store, home)
    await channel.start()
    try:
        await feed(channel, "fix the bug in the repo")
        await settle(channel)
        assert any("Now on thread t-created01" in t for t in bot.texts())
        # The new thread is subscribed right away, so its turn streams here.
        assert any(tid == "t-created01" for tid, _q in channel._subscribers)
    finally:
        await channel.stop()
    assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] == "t-created01"


async def test_message_goes_to_the_current_thread(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-current01")
    home = FakeHome(sent_to_threads=[])
    channel, bot = make_channel(tg_config, store, home)
    channel.store.set_telegram_binding(ALLOWED, None, "t-current01")
    await start_offline(channel)
    try:
        await feed(channel, "keep going")
        await settle(channel)
    finally:
        await channel.stop()
    assert home.calls == []
    # The current thread's turn ran (the fake home only records routing).
    assert [t["id"] for t, _text in channel.threads.runner.prompt_calls] == ["t-current01"]


async def test_a_turn_started_elsewhere_is_picked_up(tg_config, store):
    """A thread turn started from the web still streams into the chat."""
    store.create_thread(title="work", origin="telegram", thread_id="t-web01")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-web01")
    channel._loop = asyncio.get_running_loop()
    store.update_thread("t-web01", agent_state="running", current_turn_id="turn-web")
    watcher = asyncio.create_task(channel._watch_turns())
    try:
        for _ in range(100):  # one watch tick is TURN_WATCH_SECONDS
            if any(tid == "t-web01" for tid, _q in channel._subscribers):
                break
            await asyncio.sleep(0.05)
        assert any(tid == "t-web01" for tid, _q in channel._subscribers)
        await channel._on_event(ALLOWED, "t-web01", {"type": "chunk", "payload": {"content": "from the web"}})
        await channel._on_event(ALLOWED, "t-web01", {"type": "assistant.message", "payload": {"content": "from the web"}})
        await channel._on_event(ALLOWED, "t-web01", {"type": "turn.complete", "payload": {}})
        assert bot.texts()[-1].startswith("from the web")
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await channel.stop()


async def test_slash_home_leaves_the_thread_and_asks_home_once(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-current01")
    home = FakeHome(reply="home says hi")
    channel, bot = make_channel(tg_config, store, home)
    channel.store.set_telegram_binding(ALLOWED, None, "t-current01")
    await channel.start()
    try:
        await feed(channel, "/home what threads do I have?")
        await settle(channel)
        assert home.calls[-1] == ("what threads do I have?", "t-current01")
        assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] == "t-current01"
        await feed(channel, "/home")
        await settle(channel)
    finally:
        await channel.stop()
    assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] is None
    assert "Home agent" in bot.texts()[1]


async def test_streamed_thread_events_edit_one_message(tg_config, store):
    """chunk -> throttled edits of one placeholder; tool progress above the answer."""
    store.create_thread(title="work", origin="telegram", thread_id="t-stream01")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-stream01")
    channel.threads.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "tool", "event": "call_start", "tool_name": "bash", "turn_id": "turn-1"},
        {"type": "chunk", "content": "first part ", "turn_id": "turn-1"},
        {"type": "chunk", "content": "second part", "turn_id": "turn-1"},
        {"type": "complete", "turn_id": "turn-1"},
    ])
    await start_offline(channel)
    await channel._subscribe("t-stream01")
    try:
        await feed(channel, "go")
        await settle(channel)
        # ThreadService publishes assistant.message with the joined chunks.
        await channel.bus.deliver("t-stream01", {"thread_id": "t-stream01", "turn_id": "turn-1",
                                                 "type": "assistant.message",
                                                 "payload": {"content": "first part second part"}})
        await asyncio.sleep(0.05)
        assert len(bot.of("send_message")) == 1  # one placeholder, created by the tool call
        assert "⚙️ bash" in bot.of("send_message")[0]["text"]
        # Streaming edits show progress above the answer, then the final text.
        streamed = [c["text"] for c in bot.of("edit_message_text")]
        assert any("first part" in t for t in streamed)
        assert streamed[-1] == "first part second part"  # the turn's final message
        # The real bot wraps the emoji in ReactionTypeEmoji.
        reaction = bot.of("set_message_reaction")[-1]["reaction"][0]
        assert reaction.emoji == telegram_mod.TURN_DONE_REACTION
    finally:
        await channel.stop()


async def test_consecutive_turns_each_get_their_own_reply(tg_config, store):
    """After a finished (or failed) turn the next one starts a new placeholder."""
    store.create_thread(title="work", origin="telegram", thread_id="t-two01")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-two01")
    await start_offline(channel)
    await channel._subscribe("t-two01")
    try:
        for n, (text, frame) in enumerate([
            ("one", {"type": "chunk", "content": "first answer", "turn_id": "turn-1"}),
            ("two", {"type": "error", "error": "boom", "turn_id": "turn-2"}),
            ("three", {"type": "chunk", "content": "third answer", "turn_id": "turn-3"}),
        ]):
            channel.threads.runner.scripts.append([frame, {"type": "complete", "turn_id": f"turn-{n + 1}"}]
                                                   if frame["type"] != "error" else [frame])
            await feed(channel, text)
            await settle(channel)
            # The stream's event pump may still be finishing the reply.
            for _ in range(50):
                if not channel._streams:
                    break
                await asyncio.sleep(0.01)
        assert len(bot.of("send_message")) == 3  # one placeholder per turn
        assert bot.texts()[-1].startswith("third answer")
        assert not channel._streams
    finally:
        await channel.stop()


async def test_turn_error_is_reported_on_the_placeholder(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-err01")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-err01")
    channel.threads.runner.scripts.append([{"type": "error", "error": "boom", "turn_id": "turn-2"}])
    await start_offline(channel)
    await channel._subscribe("t-err01")
    try:
        await feed(channel, "go")
        await settle(channel)
        await asyncio.sleep(0.05)
        assert bot.texts()[-1].startswith("❌ boom")
    finally:
        await channel.stop()


# -- commands ------------------------------------------------------------------


async def test_new_creates_a_thread_and_makes_it_current(tg_config, store):
    channel, bot = make_channel(tg_config, store)
    await start_offline(channel)
    try:
        await feed(channel, "/new Fix the login bug")
        await settle(channel)
        binding = store.get_telegram_binding(ALLOWED, None)
        thread = store.get_thread(binding["current_thread_id"])
        assert thread["title"] == "Fix the login bug" and thread["origin"] == "telegram"
        assert thread["id"] in bot.texts()[-1]
        assert any(tid == binding["current_thread_id"] for tid, _ in channel._subscribers)
    finally:
        await channel.stop()


async def test_threads_lists_and_switch_selects_by_prefix(tg_config, store):
    store.create_thread(title="older", origin="web", thread_id="t-aaaa1111")
    store.create_thread(title="newer", origin="web", thread_id="t-bbbb2222")
    store.create_thread(title="archived", origin="web", thread_id="t-cccc3333")
    store.update_thread("t-cccc3333", archived_at=1.0)
    channel, bot = make_channel(tg_config, store)
    await channel.start()
    try:
        await feed(channel, "/threads")
        await settle(channel)
        listing = bot.texts()[-1]
        assert "t-aaaa1111" in listing and "t-bbbb2222" in listing
        assert "t-cccc3333" not in listing

        await feed(channel, "/switch aaaa")
        await settle(channel)
        assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] == "t-aaaa1111"

        await feed(channel, "/switch zzzz")
        await settle(channel)
        assert "No thread matches" in bot.texts()[-1]
        await feed(channel, "/switch cccc")
        await settle(channel)
        assert "archived" in bot.texts()[-1]
    finally:
        await channel.stop()


async def test_switch_ambiguous_prefix_is_refused(tg_config, store):
    store.create_thread(title="one", origin="web", thread_id="t-abcd0001")
    store.create_thread(title="two", origin="web", thread_id="t-abcd0002")
    channel, bot = make_channel(tg_config, store)
    await start_offline(channel)
    try:
        await feed(channel, "/switch abcd")
        await settle(channel)
        assert "Ambiguous" in bot.texts()[-1]
        assert store.get_telegram_binding(ALLOWED, None) is None
    finally:
        await channel.stop()


async def test_status_reports_thread_state(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-status01")
    store.update_thread("t-status01", sandbox_state="running", agent_state="running")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-status01")
    await start_offline(channel)
    try:
        await feed(channel, "/status")
        await settle(channel)
        text = bot.texts()[-1]
        assert "t-status01" in text and "Sandbox: running" in text and "Agent: running" in text
        store.set_telegram_binding(ALLOWED, None, None)
        await feed(channel, "/status")
        await settle(channel)
        assert "Home agent" in bot.texts()[1]
    finally:
        await channel.stop()


async def test_cancel_stops_the_current_thread_turn(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-cancel01")
    store.update_thread("t-cancel01", agent_state="running", current_turn_id="turn-1")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-cancel01")
    cancelled: list[str] = []

    async def fake_cancel(thread_id, *, force=False):
        cancelled.append(thread_id)
        store.update_thread(thread_id, agent_state="idle", current_turn_id=None)

    channel.threads.cancel = fake_cancel
    await start_offline(channel)
    try:
        await feed(channel, "/cancel")
        await settle(channel)
        store.update_thread("t-cancel01", agent_state="running", current_turn_id="turn-2")
        await feed(channel, "/cancel")  # second turn cancelled
        await settle(channel)
        store.update_thread("t-cancel01", agent_state="idle", current_turn_id=None)
        await feed(channel, "/cancel")  # now idle
        await settle(channel)
    finally:
        await channel.stop()
    assert cancelled == ["t-cancel01", "t-cancel01"]
    assert "no running turn" in bot.texts()[-1]


async def test_cancel_without_a_thread_stops_the_home_turn(tg_config, store):
    home = FakeHome()
    home.current_turn_id = "home-1"
    channel, bot = make_channel(tg_config, store, home)
    await start_offline(channel)
    try:
        await feed(channel, "/cancel")
        await settle(channel)
    finally:
        await channel.stop()
    assert home.cancelled == 1


async def test_archive_unbinds_and_archives(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-arch01")
    channel, bot = make_channel(tg_config, store)
    channel.store.set_telegram_binding(ALLOWED, None, "t-arch01")
    archived: list[str] = []

    async def fake_archive(thread_id):
        archived.append(thread_id)

    channel.threads.archive = fake_archive
    await start_offline(channel)
    try:
        await feed(channel, "/archive")
        await settle(channel)
    finally:
        await channel.stop()
    assert archived == ["t-arch01"]
    assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] is None


async def test_clear_resets_home_without_leaving_the_thread(tg_config, store):
    store.create_thread(title="work", origin="telegram", thread_id="t-clear01")
    home = FakeHome()
    channel, bot = make_channel(tg_config, store, home)
    channel.store.set_telegram_binding(ALLOWED, None, "t-clear01")
    await channel.start()
    try:
        await feed(channel, "/clear")
        await settle(channel)
    finally:
        await channel.stop()
    assert home.calls == [("/clear", "t-clear01")]
    assert store.get_telegram_binding(ALLOWED, None)["current_thread_id"] == "t-clear01"
    assert "New session started." in bot.texts()[0]


async def test_help_and_unknown_slash_text(tg_config, store):
    channel, bot = make_channel(tg_config, store)
    await channel.start()
    try:
        await feed(channel, "/help")
        await settle(channel)
        # Rendered with parse_mode=HTML, so "<id or prefix>" is escaped on the wire.
        assert "/switch &lt;id or prefix&gt;" in bot.texts()[-1]
        # Not one of ours: treated as text (home agent here), never dropped.
        await feed(channel, "/deploy")
        await settle(channel)
        assert "hello from home" in bot.texts()[-1]
    finally:
        await channel.stop()


# -- notify --------------------------------------------------------------------


async def test_notify_without_chat_goes_to_every_allowed_user(tg_config, store):
    channel, bot = make_channel(tg_config, store)
    await channel.start()
    try:
        await channel.notify(None, "scheduled result")
        await channel.notify(ALLOWED, "just you")
    finally:
        await channel.stop()
    assert [c["chat_id"] for c in bot.of("send_message")] == [ALLOWED, 42, ALLOWED]
    assert bot.texts()[0] == "scheduled result"


async def test_notify_broadcast_skips_a_chat_watching_a_thread(tg_config, store):
    """A chat with no home topic is not sent the home agent's chatter."""
    store.create_thread(title="work", origin="telegram", thread_id="t-notify01")
    channel, bot = make_channel(tg_config, store)
    store.set_telegram_binding(ALLOWED, None, "t-notify01")
    await channel.start()
    try:
        await channel.notify(None, "home summary")
        assert [call["chat_id"] for call in bot.of("send_message")] == [42]

        # /home (NULL binding) makes the chat eligible again.
        store.set_telegram_binding(ALLOWED, None, None)
        await channel.notify(None, "back home")
        assert [call["chat_id"] for call in bot.of("send_message")] == [42, ALLOWED, 42]
    finally:
        await channel.stop()


async def test_notify_delivers_a_targeted_result_while_the_chat_watches_a_thread(
        tg_config, store):
    """A scheduled job's report is the chat's own message, not home chatter.

    Dropping it because the chat happens to be on a thread lost the job's
    only delivery: the result stayed in the Home session and the chat never
    saw it.
    """
    store.create_thread(title="work", origin="telegram", thread_id="t-notify01")
    channel, bot = make_channel(tg_config, store)
    store.set_telegram_binding(ALLOWED, None, "t-notify01")
    await channel.start()
    try:
        await channel.notify(ALLOWED, "Scheduled task *daily*:\nall good")
    finally:
        await channel.stop()
    assert [call["chat_id"] for call in bot.of("send_message")] == [ALLOWED]
    assert "all good" in bot.texts()[-1]


async def test_notify_broadcast_reaches_a_chat_with_a_home_topic(tg_config, store):
    """One topic watching a thread must not mute the whole chat.

    The filter is per binding: a chat whose topic 77 is on a thread still has
    its home topic, which is where a broadcast belongs.
    """
    store.create_thread(title="work", origin="telegram", thread_id="t-notify01")
    channel, bot = make_channel(tg_config, store)
    store.set_telegram_binding(ALLOWED, 77, "t-notify01")
    store.set_telegram_binding(ALLOWED, None, None)
    await channel.start()
    try:
        await channel.notify(None, "home summary")
    finally:
        await channel.stop()
    assert [call["chat_id"] for call in bot.of("send_message")] == [ALLOWED, 42]


async def test_notify_skips_users_who_blocked_the_bot(tg_config, store):
    channel, bot = make_channel(tg_config, store, bot=FakeBot(fail={"send_message"}))
    await channel.start()
    try:
        await channel.notify(None, "hello")  # must not raise
    finally:
        await channel.stop()
    assert len(bot.of("send_message")) == 2  # both attempted, both refused


# -- wiring --------------------------------------------------------------------


def test_build_app_wires_the_home_agent_notify_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", str(ALLOWED))
    import ankacloud.main as main_mod

    app = main_mod.build_app(Config())
    try:
        assert app.state.telegram.enabled
        assert app.state.home.notify == app.state.telegram.notify
    finally:
        app.state.store.close()

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    app = main_mod.build_app(Config())
    try:
        assert app.state.telegram.enabled is False
        assert app.state.home.notify is None
    finally:
        app.state.store.close()
