"""Completion notifications: the notify bot, the per-thread flag, the push.

No test reaches the Telegram network: ``_FakeBot`` replaces the ``BotApi``
client in the notifier module.
"""

import asyncio

import pytest
from ankaloop.client.exceptions import PromptError
from telegram.error import TelegramError

import ankacloud.channels.notify as notify_mod
from ankacloud.channels.notify import CompletionNotifier, render_completion
from ankacloud.settings import SettingsError, SettingsService

TOKEN = "654321:AAHnotify-token"


class _FakeBot:
    """Stands in for ``BotApi``: records sendMessage, no network."""

    sent: list[dict] = []
    fail_chats: set[str] = set()

    def __init__(self, token: str) -> None:
        self.token = token

    async def send_message(self, chat_id, text):
        if str(chat_id) in type(self).fail_chats:
            raise TelegramError("Forbidden: bot was blocked by the user")
        type(self).sent.append({"chat_id": chat_id, "text": text})

    async def get_me(self):
        return {"id": 1, "username": "notify_test_bot"}


@pytest.fixture
def fake_bot(monkeypatch):
    _FakeBot.sent = []
    _FakeBot.fail_chats = set()
    monkeypatch.setattr(notify_mod, "BotApi", _FakeBot)
    return _FakeBot


def _service(store, env=None):
    return SettingsService(store, (env or {}).get)


# -- settings ------------------------------------------------------------------


def test_notify_settings_are_stored_masked_and_fall_back_to_the_env(store):
    service = _service(store, {"NOTIFY_TELEGRAM_BOT_TOKEN": "111:env", "NOTIFY_TELEGRAM_CHAT_IDS": "42"})
    assert service.notifications()["enabled"] is True
    assert service.notify_chat_ids() == ("42",)

    saved = service.save_notifications({"bot_token": TOKEN, "chat_ids": ["-100123", 42]})
    assert saved["bot_token"] == {"len": len(TOKEN)}  # never echoed back
    assert saved["bot_token_source"] == "db"
    assert saved["chat_ids"] == ["-100123", "42"]
    assert saved["enabled"] is True

    # the masked form the panel sends back keeps the stored token
    service.save_notifications({"bot_token": {"len": len(TOKEN)}})
    assert service.notify_bot_token() == TOKEN

    service.save_notifications({"bot_token": None})
    assert service.notify_bot_token() == "111:env"


def test_notify_settings_reject_bad_values(store):
    service = _service(store)
    with pytest.raises(SettingsError):
        service.save_notifications({"bot_token": "not-a-token"})
    with pytest.raises(SettingsError):
        service.save_notifications({"chat_ids": ["abc"]})
    # a malformed stored value disables pushes instead of raising on every turn
    store.set_setting("notify_telegram_chat_ids", "abc")
    assert service.notify_chat_ids() == ()


def test_notify_is_not_enabled_by_the_channel_bot(store):
    """The channel's token is not a notify bot: pushes stay off without one."""
    service = _service(store, {"TELEGRAM_BOT_TOKEN": "123456:CHANNEL"})
    assert service.notifications()["enabled"] is False


# -- rendering and pushing -------------------------------------------------------


def test_render_completion_names_the_thread_and_escapes_it():
    text = render_completion({"id": "t-1", "title": "Fix <login> & logout", "project_name": "ankacloud"},
                             "completed")
    assert "✅ Thread finished" in text
    assert "Fix &lt;login&gt; &amp; logout" in text
    assert "t-1 · ankacloud" in text
    failed = render_completion({"id": "t-2", "title": "x"}, "failed", "boom <b>")
    assert "❌ Thread failed" in failed and "boom &lt;b&gt;" in failed


async def test_push_goes_to_every_chat_and_survives_one_blocked(store, fake_bot):
    settings = _service(store)
    settings.save_notifications({"bot_token": TOKEN, "chat_ids": ["1", "2"]})
    fake_bot.fail_chats = {"2"}
    await CompletionNotifier(settings, store).push({"id": "t-1", "title": "demo"}, "completed")
    assert [s["chat_id"] for s in fake_bot.sent] == ["1"]
    assert "demo" in fake_bot.sent[0]["text"]


async def test_push_without_configuration_sends_nothing(store, fake_bot):
    await CompletionNotifier(_service(store), store).push({"id": "t-1", "title": "demo"}, "completed")
    assert fake_bot.sent == []


async def test_only_threads_flagged_for_notify_are_pushed(service, store, fake_bot):
    settings = _service(store)
    settings.save_notifications({"bot_token": TOKEN, "chat_ids": ["1"]})
    notifier = CompletionNotifier(settings, store)
    service.on_turn_finished = notifier.on_turn_finished

    quiet = service.create_thread(title="quiet")
    loud = service.create_thread(title="loud", notify_on_complete=True)
    notifier.on_turn_finished(quiet["id"], "completed")
    notifier.on_turn_finished(loud["id"], "completed")
    await asyncio.gather(*notifier._tasks)
    assert len(fake_bot.sent) == 1
    assert "loud" in fake_bot.sent[0]["text"]


# -- the hook itself -------------------------------------------------------------


async def test_each_terminal_outcome_reaches_the_hook_once(service, monkeypatch):
    """Completed, failed and cancelled turns each notify exactly once."""
    calls: list[tuple[str, str]] = []
    service.on_turn_finished = lambda tid, status, error=None: calls.append((tid, status))

    def script(*frames):
        service.runner.scripts.append([{"type": "start", "turn_id": "turn-1"}, *frames])

    done = service.create_thread(title="done")
    script({"type": "complete", "turn_id": "turn-1", "status": "completed"})
    await service.send(done["id"], "go")
    await asyncio.wait_for(service._turn_tasks[done["id"]], timeout=2)

    failed = service.create_thread(title="failed")
    script({"type": "error", "turn_id": "turn-1", "error": "provider boom"})
    await service.send(failed["id"], "go")
    await asyncio.wait_for(service._turn_tasks[failed["id"]], timeout=2)

    cancelled = service.create_thread(title="cancelled")

    async def dropped(thread, text):
        yield {"type": "start", "turn_id": "turn-1"}
        raise PromptError("Stream failed: read timeout")

    monkeypatch.setattr(service.runner, "prompt", dropped)
    service.runner.recover_results.append({"status": "cancelled"})
    await service.send(cancelled["id"], "go")
    await asyncio.wait_for(service._turn_tasks[cancelled["id"]], timeout=2)

    assert calls == [(done["id"], "completed"), (failed["id"], "failed"),
                     (cancelled["id"], "cancelled")]


# -- the API ---------------------------------------------------------------------


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    from fastapi.testclient import TestClient

    import ankacloud.main as main_mod
    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    app = main_mod.build_app()
    return TestClient(app), app


def test_api_creates_a_notifying_thread_and_refuses_it_when_unconfigured(tmp_path, monkeypatch):
    client, app = _client(tmp_path, monkeypatch)
    try:
        r = client.post("/api/threads", json={"title": "x", "notify_on_complete": True})
        assert r.status_code == 400 and "Notifications" in r.json()["detail"]

        assert client.put("/api/settings/notifications",
                          json={"bot_token": TOKEN, "chat_ids": ["1"]}).json()["enabled"] is True
        r = client.post("/api/threads", json={"title": "x", "notify_on_complete": True})
        assert r.status_code == 200 and r.json()["notify_on_complete"] == 1
        listed = client.get("/api/threads").json()["threads"]
        assert listed[0]["notify_on_complete"] == 1

        # the settings endpoint never echoes the token
        assert client.get("/api/settings/notifications").json()["bot_token"] == {"len": len(TOKEN)}
    finally:
        app.state.store.close()


def test_build_app_wires_the_notifier_hook(tmp_path, monkeypatch):
    client, app = _client(tmp_path, monkeypatch)
    try:
        assert app.state.threads.on_turn_finished == app.state.notifier.on_turn_finished
    finally:
        app.state.store.close()


# -- the thread id links back to the Web UI --------------------------------------


@pytest.mark.parametrize("url,expected", [
    (None, "t-1 · ankacloud"),
    ("", "t-1 · ankacloud"),
    ("   ", "t-1 · ankacloud"),
    ("https://anka.example", '<a href="https://anka.example/#/threads/t-1">t-1</a> · ankacloud'),
    ("https://anka.example/", '<a href="https://anka.example/#/threads/t-1">t-1</a> · ankacloud'),
    ("https://anka.example///", '<a href="https://anka.example/#/threads/t-1">t-1</a> · ankacloud'),
    # A bare host (an env var typed without a scheme) still opens.
    ("anka.example.com/", '<a href="https://anka.example.com/#/threads/t-1">t-1</a> · ankacloud'),
])
def test_render_completion_links_the_thread_id_when_a_public_url_is_set(url, expected):
    text = render_completion({"id": "t-1", "title": "demo", "project_name": "ankacloud"},
                             "completed", public_url=url)
    assert text.splitlines()[-1] == expected


def test_render_completion_escapes_the_link_target():
    text = render_completion({"id": "t-1"}, "completed", public_url='https://a.example/"onload')
    assert '"onload' not in text and "&quot;onload" in text


async def test_push_links_the_thread_from_the_stored_public_url(store, fake_bot):
    settings = _service(store)
    settings.save_notifications({"bot_token": TOKEN, "chat_ids": ["1"]})
    settings.save_memory({"public_url": "https://anka.example/"})
    await CompletionNotifier(settings, store).push({"id": "t-1", "title": "demo"}, "completed")
    assert 'href="https://anka.example/#/threads/t-1"' in fake_bot.sent[0]["text"]
