"""Completion pushes: "thread finished" notices to a Telegram chat.

Deliberately not the channel's bot (``channels/telegram.py``): that one runs a
long poll on its token, and a push must never wait on the poller's process
state or delay a turn. This sender owns its own Bot API client, only calls
``sendMessage``, and sends from a background task. Settings are read on every
push, so saving them in the Web UI applies to the next finished turn.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os

import httpx
from telegram.error import TelegramError

from ..settings import SettingsService, thread_link
from ..store import Store

logger = logging.getLogger(__name__)

# status -> heading; a failed turn also carries its error line.
HEADINGS = {"completed": "✅ Thread finished", "failed": "❌ Thread failed",
            "cancelled": "⏹ Thread cancelled"}
SEND_TIMEOUT_SECONDS = 15.0


def render_completion(thread: dict, status: str, error: str | None = None,
                      public_url: str | None = None) -> str:
    """The push text: which thread, its title, and how it ended.

    HTML parse mode, so every thread-controlled value is escaped; the title
    and the error are agent output and must not be able to inject markup. The
    thread id links to the Web UI when a public URL is configured, and stays a
    plain id otherwise (the deploy may be reachable only on a private network).
    """
    title = " ".join(str(thread.get("title") or "").split())[:120] or "(untitled)"
    lines = [f"<b>{HEADINGS.get(status, 'Thread ' + status)}</b>",
             html.escape(title, quote=False)]
    if status == "failed" and error:
        lines.append(html.escape(" ".join(error.split())[:300], quote=False))
    thread_id = str(thread.get("id") or "")
    link = thread_link(public_url, thread_id) if thread_id else ""
    meta = [f'<a href="{html.escape(link, quote=True)}">{html.escape(thread_id)}</a>'
            if link != thread_id else html.escape(thread_id)]
    if thread.get("project_name"):
        meta.append(html.escape(str(thread["project_name"]), quote=False))
    lines.append(" · ".join(meta))
    return "\n".join(lines)


class BotApi:
    """The two Bot API calls notifications need, over one bot token.

    Plain HTTP instead of ``telegram.Bot``: the sender only needs
    ``sendMessage``/``getMe``, and a client that can do nothing else cannot
    touch the channel's polling.
    """

    def __init__(self, token: str, base_url: str | None = None) -> None:
        self.token = token
        # NOTIFY_TELEGRAM_API_BASE lets a self-hosted Bot API server take the
        # pushes without any code change.
        self.base_url = (base_url or os.environ.get("NOTIFY_TELEGRAM_API_BASE")
                         or "https://api.telegram.org").rstrip("/")

    async def call(self, method: str, params: dict) -> dict:
        """POST one Bot API method; returns its ``result``."""
        url = f"{self.base_url}/bot{self.token}/{method}"
        async with httpx.AsyncClient(timeout=SEND_TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=params)
        try:
            payload = response.json()
        except ValueError:
            raise TelegramError(f"Bot API returned {response.status_code}") from None
        if not payload.get("ok"):
            # The Bot API reports failures in the body, not the status code.
            raise TelegramError(payload.get("description") or f"Bot API error {response.status_code}")
        return payload.get("result") or {}

    async def send_message(self, chat_id: str, text: str) -> None:
        await self.call("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})

    async def get_me(self) -> dict:
        return await self.call("getMe", {})


class CompletionNotifier:
    """Pushes a thread's terminal outcome once per configured chat."""

    def __init__(self, settings: SettingsService, store: Store, *,
                 client_factory: type[BotApi] | None = None) -> None:
        self.settings = settings
        self.store = store
        # Resolved per call: the class is patchable in tests, and a future
        # client needs no change at construction time.
        self._client_factory = client_factory
        self._tasks: set[asyncio.Task] = set()

    def client(self, token: str) -> BotApi:
        return (self._client_factory or BotApi)(token)

    def on_turn_finished(self, thread_id: str, status: str, error: str | None = None) -> None:
        """ThreadService hook: a turn ended; spawn the push and return at once."""
        thread = self.store.get_thread(thread_id)
        if thread is None or not thread.get("notify_on_complete"):
            return
        task = asyncio.create_task(self.push(thread, status, error))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def check(self, token: str | None = None) -> dict:
        """Ask Telegram who a token belongs to (getMe); never stores it."""
        token = token or self.settings.notify_bot_token()
        token = token.strip()
        if not token:
            return {"ok": False, "error": "no notify bot token configured"}
        try:
            me = await self.client(token).get_me()
        except Exception as exc:  # TelegramError, network, bad token
            return {"ok": False, "error": str(exc) or type(exc).__name__}
        return {"ok": True, "username": me.get("username"), "id": me.get("id")}

    async def push(self, thread: dict, status: str, error: str | None = None) -> None:
        """Send to every configured chat; a failure is logged, never raised."""
        token = self.settings.notify_bot_token()
        chat_ids = self.settings.notify_chat_ids()
        if not token or not chat_ids:
            logger.info("notify: not configured; %s (%s) not pushed",
                        thread.get("id"), status)
            return
        text = render_completion(thread, status, error, self.settings.public_url())
        client = self.client(token)
        for chat_id in chat_ids:
            try:
                await client.send_message(chat_id, text)
            except (TelegramError, httpx.HTTPError) as exc:
                # A chat that never started the bot answers 403; the remaining
                # chats still get their push.
                logger.warning("notify: %s could not reach chat %s: %s",
                               thread.get("id"), chat_id, exc)
