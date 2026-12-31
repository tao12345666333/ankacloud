"""Sandbox settings every provider shares, plus the Web-owned overrides.

The provider-specific part of a sandbox's configuration lives in
``sandbox_providers`` rows (see ``providers.py``); these settings apply to all
of them: how long a sandbox lives, when an idle one is parked or killed, and
the default machine size. Each value is read from SQLite (``settings``, what
the Web UI writes) first and the environment second, so a deployment
configured through ``/etc/ankacloud/env`` keeps working unchanged.
"""

from __future__ import annotations

from collections.abc import Callable

from ..store import Store

# setting key -> (environment variable, default)
SANDBOX_SETTING_DEFAULTS: dict[str, tuple[str, str]] = {
    "sandbox_timeout_seconds": ("SANDBOX_TIMEOUT_SECONDS", "600"),
    "idle_pause_minutes": ("IDLE_PAUSE_MINUTES", "10"),
    "paused_kill_hours": ("PAUSED_KILL_HOURS", "24"),
    "sandbox_vcpu": ("SANDBOX_VCPU", "2"),
    "sandbox_ram_mb": ("SANDBOX_RAM_MB", "2048"),
}

# What the sandbox settings form shows: (key, label, help).
SANDBOX_SETTING_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("sandbox_timeout_seconds", "Sandbox lifetime (s)",
     "How long a freshly created sandbox lives before the provider reaps it. A running turn keeps extending it."),
    ("idle_pause_minutes", "Pause after idle (min)",
     "An idle sandbox is parked (or killed, on a provider without pause) after this many minutes."),
    ("paused_kill_hours", "Kill paused after (h)",
     "A paused sandbox is killed after this long; the next message recreates it from the control plane's session backup."),
    ("sandbox_vcpu", "Default vCPU",
     "Machine size for projects that do not set their own. Applied only by providers that can size a sandbox per "
     "thread (Luxor, Runta, InstaBox, Tensorlake, KookaBox, Docker); an E2B or GMI sandbox takes its size from its "
     "template's build, and a Sandcovery sandbox from its slug, so "
     "these are ignored there."),
    ("sandbox_ram_mb", "Default RAM (MB)",
     "Machine size for projects that do not set their own (same caveat as vCPU)."),
)


class SandboxSettings:
    def __init__(self, store: Store, env: Callable[[str], str | None] | None = None) -> None:
        self.store = store
        self._env = env

    def raw(self, key: str) -> str | None:
        stored = self.store.get_setting(key)
        if stored is not None:
            return stored
        env_name, default = SANDBOX_SETTING_DEFAULTS[key]
        value = self._env(env_name) if self._env is not None else None
        return value if value not in (None, "") else default

    def int(self, key: str) -> int:
        try:
            return int(self.raw(key) or SANDBOX_SETTING_DEFAULTS[key][1])
        except ValueError:
            return int(SANDBOX_SETTING_DEFAULTS[key][1])

    def source(self, key: str) -> str:
        if self.store.get_setting(key) is not None:
            return "db"
        env_name = SANDBOX_SETTING_DEFAULTS[key][0]
        return "env" if self._env is not None and self._env(env_name) else "none"

    @property
    def timeout_seconds(self) -> int:
        return self.int("sandbox_timeout_seconds")

    @property
    def idle_pause_minutes(self) -> int:
        return self.int("idle_pause_minutes")

    @property
    def paused_kill_hours(self) -> int:
        return self.int("paused_kill_hours")

    @property
    def vcpu(self) -> int:
        return self.int("sandbox_vcpu")

    @property
    def ram_mb(self) -> int:
        return self.int("sandbox_ram_mb")

    def as_dict(self) -> dict:
        return {
            "fields": [{"key": k, "label": label, "help": help} for k, label, help in SANDBOX_SETTING_FIELDS],
            "values": {key: self.int(key) for key in SANDBOX_SETTING_DEFAULTS},
            "sources": {key: self.source(key) for key in SANDBOX_SETTING_DEFAULTS},
        }

    def save(self, body: dict) -> dict:
        """Store any of the sandbox settings; a null value clears it (env applies)."""
        from ..settings import SettingsError

        # The form posts flat values; the GET shape ({"values": {...}}) is
        # accepted too, so a round-tripped document saves unchanged.
        values = body.get("values")
        if isinstance(values, dict):
            body = values
        for key, value in body.items():
            if key not in SANDBOX_SETTING_DEFAULTS:
                raise SettingsError(400, f"unknown sandbox setting {key!r}")
            if value is None:
                self.store.delete_setting(key)
                continue
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise SettingsError(400, f"{key} must be a number")
            try:
                n = int(value)
            except (TypeError, ValueError):
                raise SettingsError(400, f"{key} must be a number") from None
            if n < 0:
                raise SettingsError(400, f"{key} must not be negative")
            self.store.set_setting(key, str(n))
        return self.as_dict()
