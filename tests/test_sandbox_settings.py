import pytest

"""Sandbox settings (Web UI first, env second) for every provider."""

from ankacloud.sandbox.settings import SandboxSettings


def test_sandbox_settings_fall_back_to_env(store):
    svc = SandboxSettings(store, {"IDLE_PAUSE_MINUTES": "7"}.get)
    assert svc.int("idle_pause_minutes") == 7
    assert svc.source("idle_pause_minutes") == "env"
    # stored value wins over env
    store.set_setting("idle_pause_minutes", "3")
    assert svc.int("idle_pause_minutes") == 3
    assert svc.source("idle_pause_minutes") == "db"
    # clearing returns to env
    store.delete_setting("idle_pause_minutes")
    assert svc.int("idle_pause_minutes") == 7


def test_sandbox_settings_save_validates(store):
    svc = SandboxSettings(store, {}.get)
    result = svc.save({"sandbox_timeout_seconds": 900})
    assert result["values"]["sandbox_timeout_seconds"] == 900
    with pytest.raises(Exception):
        svc.save({"sandbox_timeout_seconds": "abc"})
    with pytest.raises(Exception):
        svc.save({"bogus": 1})


def test_sandbox_settings_accept_flat_or_values_wrapped(store):
    svc = SandboxSettings(store, {}.get)
    assert svc.save({"values": {"idle_pause_minutes": 5}})["values"]["idle_pause_minutes"] == 5
