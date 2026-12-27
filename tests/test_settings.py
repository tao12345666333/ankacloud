"""Settings the Web UI owns: stored in SQLite, environment as the fallback."""

import pytest

from ankacloud.settings import (
    SettingsError,
    SettingsService,
    parse_user_ids,
)

TOKEN = "123456:AAHtest-token"


def _service(store, env=None):
    return SettingsService(store, (env or {}).get)


def test_stored_setting_wins_over_the_environment(store):
    env = {"TELEGRAM_BOT_TOKEN": "env-token", "TELEGRAM_ALLOWED_USER_IDS": "1,2"}
    service = _service(store, env)
    assert (service.telegram_token(), service.source("telegram_bot_token")) == ("env-token", "env")

    store.set_setting("telegram_bot_token", TOKEN)
    assert (service.telegram_token(), service.source("telegram_bot_token")) == (TOKEN, "db")
    # the env value is still what the whitelist falls back to
    assert service.telegram_allowed_user_ids() == (1, 2)


def test_clearing_a_setting_falls_back_to_the_environment(store):
    service = _service(store, {"TELEGRAM_BOT_TOKEN": "env-token"})
    service.save_telegram({"bot_token": TOKEN})
    assert service.telegram_token() == TOKEN
    service.save_telegram({"bot_token": None})
    assert service.telegram_token() == "env-token"
    service.save_telegram({"bot_token": ""})
    assert service.telegram_token() == "env-token"


def test_masked_token_keeps_the_stored_value(store):
    """The panel shows {"len": n}; sending it back must not wipe the token."""
    service = _service(store)
    service.save_telegram({"bot_token": TOKEN})
    masked = service.telegram()["bot_token"]
    assert masked == {"len": len(TOKEN)}
    service.save_telegram({"bot_token": masked, "allowed_user_ids": [123456789]})
    assert service.telegram_token() == TOKEN
    assert service.telegram_allowed_user_ids() == (123456789,)


def test_saving_settings_never_returns_the_token(store):
    service = _service(store)
    result = service.save_telegram({"bot_token": TOKEN})
    assert TOKEN not in str(result)
    assert result["bot_token"] == {"len": len(TOKEN)}


def test_allowed_user_ids_are_validated_and_deduplicated(store):
    service = _service(store)
    service.save_telegram({"allowed_user_ids": "123456789, 123456789, 42"})
    assert service.telegram_allowed_user_ids() == (123456789, 42)
    with pytest.raises(SettingsError):
        service.save_telegram({"allowed_user_ids": "123456789, bob"})
    # a stored value is still the old one after the rejected save
    assert service.telegram_allowed_user_ids() == (123456789, 42)
    assert parse_user_ids(" 7 , 8 ") == [7, 8]


def test_a_malformed_stored_whitelist_does_not_take_the_channel_down(store):
    store.set_setting("telegram_allowed_user_ids", "oops")
    assert _service(store).telegram_allowed_user_ids() == ()


def test_a_bot_token_must_look_like_one(store):
    with pytest.raises(SettingsError):
        _service(store).save_telegram({"bot_token": "not-a-token"})


# ---- memory API settings ---------------------------------------------------

def test_memory_token_is_masked_and_a_masked_value_keeps_it(store):
    service = _service(store)
    assert service.memory()["token"] is None
    assert service.memory()["token_source"] == "none"

    service.save_memory({"token": "k" * 40})
    assert service.memory_token() == "k" * 40
    assert service.memory()["token"] == {"len": 40}
    assert service.memory()["token_source"] == "db"

    # the masked round trip must not wipe the key
    service.save_memory({"token": service.memory()["token"]})
    assert service.memory_token() == "k" * 40


def test_memory_token_falls_back_to_the_environment(store):
    service = _service(store, {"ANKACLOUD_MEMORY_TOKEN": "env-key"})
    assert service.memory_token() == "env-key"
    service.save_memory({"token": "db-key"})
    assert service.memory_token() == "db-key"
    service.save_memory({"token": None})
    assert service.memory_token() == "env-key"


def test_memory_urls_are_validated_and_normalized(store):
    service = _service(store)
    service.save_memory({"public_url": "https://ankacloud.example.com/"})
    assert service.public_url() == "https://ankacloud.example.com"
    # memory URL defaults to the public one
    assert service.memory_public_url() == "https://ankacloud.example.com"
    service.save_memory({"memory_public_url": "https://mem.example.com"})
    assert service.memory_public_url() == "https://mem.example.com"
    with pytest.raises(SettingsError):
        service.save_memory({"public_url": "ankacloud.example.com"})
    # credentials / query strings are refused at save time too, so they can
    # never reach a sandbox's config.toml without running preflight first
    for bad in ("https://user:pass@ankacloud.example.com",
                "https://ankacloud.example.com/?token=secret",
                "https://ankacloud.example.com/#frag"):
        with pytest.raises(SettingsError):
            service.save_memory({"memory_public_url": bad})
    assert service.memory_public_url() == "https://mem.example.com"


def test_thread_memory_token_is_per_thread_hmac(store):
    service = _service(store)
    service.save_memory({"token": "key"})
    a, b = service.thread_memory_token("t-a"), service.thread_memory_token("t-b")
    assert a != b and len(a) == 64
    # stable for the same key + thread
    assert service.thread_memory_token("t-a") == a


def test_config_reads_the_web_ui_memory_token(store):
    """Config is built once at startup; saving in the UI must still apply."""
    from ankacloud.config import Config

    service = _service(store)
    config = Config()
    config.settings_override = service
    assert config.effective_memory_token == ""
    service.save_memory({"token": "k" * 32})
    assert config.effective_memory_token == "k" * 32
    assert config.thread_memory_token("t-1") == service.thread_memory_token("t-1")
