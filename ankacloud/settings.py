"""Settings the Web UI owns, with the environment as the fallback.

A setting is stored in SQLite (``settings`` table) and takes precedence over
the environment variable of the same name. With nothing stored, the env value
still applies, so a deployment configured through ``/etc/ankacloud/env`` keeps
working after an upgrade — and a deployment configured through the Web UI
needs no environment variable at all.

The token is a credential: it is written like a provider key (same trust
boundary: plaintext in SQLite) and never leaves the control plane unmasked.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import Callable
from typing import Any

from .store import Store

logger = logging.getLogger("ankacloud.settings")

# setting key -> environment variable it falls back to
TELEGRAM_BOT_TOKEN = "telegram_bot_token"
TELEGRAM_ALLOWED_USER_IDS = "telegram_allowed_user_ids"
TELEGRAM_SETTING_KEYS = {
    TELEGRAM_BOT_TOKEN: "TELEGRAM_BOT_TOKEN",
    TELEGRAM_ALLOWED_USER_IDS: "TELEGRAM_ALLOWED_USER_IDS",
}

# A bot of its own for "thread finished" pushes. It is deliberately not the
# channel's bot: the channel runs a long poll on its token, and mixing push
# traffic into it would couple notifications to the polling process.
NOTIFY_TELEGRAM_BOT_TOKEN = "notify_telegram_bot_token"
NOTIFY_TELEGRAM_CHAT_IDS = "notify_telegram_chat_ids"
NOTIFY_SETTING_KEYS = {
    NOTIFY_TELEGRAM_BOT_TOKEN: "NOTIFY_TELEGRAM_BOT_TOKEN",
    NOTIFY_TELEGRAM_CHAT_IDS: "NOTIFY_TELEGRAM_CHAT_IDS",
}

# The memory API a sandbox calls back into. The token is an HMAC key (each
# thread gets HMAC(key, thread_id)), so changing it invalidates every sandbox
# already configured with the old one — they keep working until they are
# recreated, which is the same rule as a profile push.
MEMORY_TOKEN = "memory_token"
MEMORY_PUBLIC_URL = "memory_public_url"
PUBLIC_URL = "public_url"
MEMORY_SETTING_KEYS = {
    MEMORY_TOKEN: "ANKACLOUD_MEMORY_TOKEN",
    MEMORY_PUBLIC_URL: "ANKACLOUD_MEMORY_PUBLIC_URL",
    PUBLIC_URL: "ANKACLOUD_PUBLIC_URL",
}


def base_url(url: str | None) -> str:
    """A usable ``scheme://host`` prefix, or "" when none is configured.

    The value comes from a form or an environment variable, so it may carry a
    trailing slash or no scheme at all ("ankacloud.example.com"); both would
    produce a link nobody can open.
    """
    value = (url or "").strip().rstrip("/")
    if not value:
        return ""
    if not value.startswith(("http://", "https://")):
        value = f"https://{value}"
    return value


def thread_link(url: str | None, thread_id: str) -> str:
    """The Web UI address of a thread, or the bare id when no URL is set."""
    base = base_url(url)
    return f"{base}/#/threads/{thread_id}" if base else thread_id


class SettingsError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def parse_user_ids(value: str | None) -> list[int]:
    """``"123, 456"`` -> ``[123, 456]``; non-numeric entries are rejected.

    Silently dropping a typo here would look like a whitelist that ignores
    its user, so a bad entry is an error instead.
    """
    ids: list[int] = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise SettingsError(400, f"user id {part!r} is not a number")
        ids.append(int(part))
    return list(dict.fromkeys(ids))


def parse_chat_ids(value: str | None) -> list[str]:
    """``"-100123, 456"`` -> ``["-100123", "456"]`` (group chats are negative)."""
    ids: list[str] = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not (part.isdigit() or (part.startswith("-") and part[1:].isdigit())):
            raise SettingsError(400, f"chat id {part!r} is not a number")
        ids.append(part)
    return list(dict.fromkeys(ids))


def mask_token(value: str) -> dict[str, int]:
    return {"len": len(value)}


class SettingsService:
    """Reads settings from the store, falling back to the environment.

    ``env`` is the process environment (``os.environ``); it is read on every
    access so tests and a restarted process both see the current values.
    """

    def __init__(self, store: Store, env: Callable[[str], str | None] | None = None) -> None:
        self.store = store
        self._env = env

    # -- read ----------------------------------------------------------------

    def value(self, key: str) -> str | None:
        """The stored value, else the environment variable, else None."""
        stored = self.store.get_setting(key)
        if stored is not None:
            return stored
        env_name = {**TELEGRAM_SETTING_KEYS, **MEMORY_SETTING_KEYS}.get(key, key.upper())
        return self._env(env_name) if self._env is not None else None

    def source(self, key: str) -> str:
        """Where the effective value comes from: ``db``, ``env`` or ``none``."""
        if self.store.get_setting(key) is not None:
            return "db"
        return "env" if self.value(key) else "none"

    def telegram_token(self) -> str:
        return (self.value(TELEGRAM_BOT_TOKEN) or "").strip()

    def telegram_allowed_user_ids(self) -> tuple[int, ...]:
        """A malformed stored/env value must not take the channel down."""
        try:
            return tuple(parse_user_ids(self.value(TELEGRAM_ALLOWED_USER_IDS)))
        except SettingsError as exc:
            logger.warning("telegram: ignoring allowed user ids (%s)", exc.detail)
            return ()

    # -- memory API ----------------------------------------------------------

    def memory_token(self) -> str:
        """The HMAC key for per-thread memory tokens (empty = API disabled)."""
        return (self.value(MEMORY_TOKEN) or "").strip()

    def memory_public_url(self) -> str:
        """Where sandboxes reach the memory API; empty falls back to public_url."""
        return ((self.value(MEMORY_PUBLIC_URL) or "").strip()
                or (self.value(PUBLIC_URL) or "").strip())

    def public_url(self) -> str:
        return (self.value(PUBLIC_URL) or "").strip()

    def thread_memory_token(self, thread_id: str) -> str:
        """HMAC(key, thread_id): a sandbox only holds its own thread's token."""
        key = self.memory_token()
        if not key:
            return ""
        return hmac.new(key.encode(), thread_id.encode(), hashlib.sha256).hexdigest()

    def memory(self) -> dict:
        """The memory settings as the UI sees them: the token masked."""
        token = self.memory_token()
        return {
            "token": mask_token(token) if token else None,
            "token_source": self.source(MEMORY_TOKEN),
            "public_url": self.public_url(),
            "public_url_source": self.source(PUBLIC_URL),
            "memory_public_url": self.memory_public_url(),
            "memory_public_url_source": self.source(MEMORY_PUBLIC_URL)
            if self.store.get_setting(MEMORY_PUBLIC_URL) is not None else self.source(PUBLIC_URL),
        }

    def save_memory(self, body: dict[str, Any]) -> dict:
        """Store the memory settings; null/"" clears one (env applies again).

        A masked token (``{"len": n}``) keeps the stored value, like the bot
        token. A plain URL must be http(s); a bare host would silently produce
        a config.toml the sandbox cannot parse.
        """
        # The form (and the API) use the short names; the store uses the keys.
        aliases = {"token": MEMORY_TOKEN, "public_url": PUBLIC_URL,
                   "memory_public_url": MEMORY_PUBLIC_URL}
        for alias, key in aliases.items():
            if alias not in body:
                continue
            value = body[alias]
            if key == MEMORY_TOKEN:
                if isinstance(value, dict):
                    if "len" not in value:
                        raise SettingsError(400, 'token must be a string or {"len": n}')
                elif value is None:
                    self.store.delete_setting(MEMORY_TOKEN)
                elif isinstance(value, str):
                    value = value.strip()
                    if value:
                        self.store.set_setting(MEMORY_TOKEN, value)
                    else:
                        self.store.delete_setting(MEMORY_TOKEN)
                else:
                    raise SettingsError(400, 'token must be a string or {"len": n}')
                continue
            if value is None or (isinstance(value, str) and not value.strip()):
                self.store.delete_setting(key)
                continue
            if not isinstance(value, str):
                raise SettingsError(400, f"{key} must be a URL")
            url = value.strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                raise SettingsError(400, f"{key} must start with http:// or https://")
            from .memory.probe import url_has_credentials

            if url_has_credentials(url):
                raise SettingsError(400, f"{key} must not include credentials or a "
                                         "query string/fragment")
            self.store.set_setting(key, url)
        return self.memory()

    # -- write ---------------------------------------------------------------

    def save_telegram(self, body: dict[str, Any]) -> dict:
        """Store the Telegram settings; an absent field keeps what is stored.

        ``bot_token``: a string sets it, ``{"len": n}`` keeps the stored one
        (that is what the masked GET returns), null/"" clears it — after which
        the environment value applies again, if there is one.
        """
        if "bot_token" in body:
            token = body["bot_token"]
            if isinstance(token, dict):
                if "len" not in token:
                    raise SettingsError(400, "bot_token must be a string or {\"len\": n}")
            elif token is None:
                self.store.delete_setting(TELEGRAM_BOT_TOKEN)
            elif isinstance(token, str):
                token = token.strip()
                if token:
                    if ":" not in token:
                        raise SettingsError(400, "a bot token looks like 123456:ABC-DEF…")
                    self.store.set_setting(TELEGRAM_BOT_TOKEN, token)
                else:
                    self.store.delete_setting(TELEGRAM_BOT_TOKEN)
            else:
                raise SettingsError(400, "bot_token must be a string or {\"len\": n}")

        if "allowed_user_ids" in body:
            ids = body["allowed_user_ids"]
            if ids is None:
                self.store.delete_setting(TELEGRAM_ALLOWED_USER_IDS)
            elif isinstance(ids, str) or isinstance(ids, list):
                raw = ids if isinstance(ids, str) else ",".join(str(i) for i in ids)
                parsed = parse_user_ids(raw)
                if parsed:
                    self.store.set_setting(TELEGRAM_ALLOWED_USER_IDS, ",".join(map(str, parsed)))
                else:
                    self.store.delete_setting(TELEGRAM_ALLOWED_USER_IDS)
            else:
                raise SettingsError(400, "allowed_user_ids must be a list of ids or a string")
        return self.telegram()

    def telegram(self) -> dict:
        """The Telegram settings as the UI sees them: token masked."""
        token = self.telegram_token()
        return {
            "bot_token": mask_token(token) if token else None,
            "bot_token_source": self.source(TELEGRAM_BOT_TOKEN),
            "allowed_user_ids": list(self.telegram_allowed_user_ids()),
            "allowed_user_ids_source": self.source(TELEGRAM_ALLOWED_USER_IDS),
        }

    # -- completion notifications ---------------------------------------------

    def notify_bot_token(self) -> str:
        """Token of the bot that pushes "thread finished" notices (empty = off)."""
        return (self.value(NOTIFY_TELEGRAM_BOT_TOKEN) or "").strip()

    def notify_chat_ids(self) -> tuple[str, ...]:
        """Who gets the pushes; a malformed stored value disables them, never breaks a turn."""
        try:
            return tuple(parse_chat_ids(self.value(NOTIFY_TELEGRAM_CHAT_IDS)))
        except SettingsError as exc:
            logger.warning("notify: ignoring chat ids (%s)", exc.detail)
            return ()

    def notifications(self) -> dict:
        token = self.notify_bot_token()
        return {
            "bot_token": mask_token(token) if token else None,
            "bot_token_source": self.source(NOTIFY_TELEGRAM_BOT_TOKEN),
            "chat_ids": list(self.notify_chat_ids()),
            "chat_ids_source": self.source(NOTIFY_TELEGRAM_CHAT_IDS),
            "enabled": bool(token and self.notify_chat_ids()),
        }

    def save_notifications(self, body: dict[str, Any]) -> dict:
        """Store the notify bot; same masking/clearing rules as the channel's."""
        if "bot_token" in body:
            token = body["bot_token"]
            if isinstance(token, dict):
                if "len" not in token:
                    raise SettingsError(400, "bot_token must be a string or {\"len\": n}")
            elif token is None:
                self.store.delete_setting(NOTIFY_TELEGRAM_BOT_TOKEN)
            elif isinstance(token, str):
                token = token.strip()
                if token:
                    if ":" not in token:
                        raise SettingsError(400, "a bot token looks like 123456:ABC-DEF…")
                    self.store.set_setting(NOTIFY_TELEGRAM_BOT_TOKEN, token)
                else:
                    self.store.delete_setting(NOTIFY_TELEGRAM_BOT_TOKEN)
            else:
                raise SettingsError(400, "bot_token must be a string or {\"len\": n}")

        if "chat_ids" in body:
            ids = body["chat_ids"]
            if ids is None:
                self.store.delete_setting(NOTIFY_TELEGRAM_CHAT_IDS)
            elif isinstance(ids, (str, list)):
                raw = ids if isinstance(ids, str) else ",".join(str(i) for i in ids)
                parsed = parse_chat_ids(raw)
                if parsed:
                    self.store.set_setting(NOTIFY_TELEGRAM_CHAT_IDS, ",".join(parsed))
                else:
                    self.store.delete_setting(NOTIFY_TELEGRAM_CHAT_IDS)
            else:
                raise SettingsError(400, "chat_ids must be a list of ids or a string")
        return self.notifications()
