"""LLM-generated thread titles.

A thread is created with a placeholder title ("New thread"), and every thread
used to keep it, so the sidebar listed a wall of identical names. The
:class:`TitleService` names such a thread from its first message, once:

- :meth:`TitleService.seed` runs as that message arrives and titles the thread
  with the user's own words, no model call. The completion push is sent when
  the turn ends, and a first turn can fail or be cancelled before any model
  answers, so the push must not find the placeholder title still in the
  database;
- :meth:`TitleService.maybe_generate` asks the model when that message's turn
  ends, with the assistant's answer alongside it, and makes the name final.

Nothing about the message is judged here: not its length, its script, or
whether it is a greeting rather than a task. The model is the one that reads
it, and it may decline a conversation with no subject yet ("hi", "谢谢"), in
which case the user's words stay. A thread that was named — by the model, or by
the user who renamed it — is never renamed again. The next name is the user's
to choose.

Cost is the design constraint: titles are the highest-frequency LLM call the
control plane makes (every thread, not every turn), so each thread gets at most
one tiny prompt, on the cheapest configured model, at reasoning effort ``none``.
The transcript is trimmed hard: the first message, and the end of its answer.
Tool calls and reasoning never reach the prompt — they are not part of the
thread's subject.

A title the user set is never overwritten: ``threads.titles_generated`` is 1
once the name is final (the user's own, the model's, or the model's refusal),
and the placeholder and the branch slug derived from it do not count as one.
``threads.title_seeded`` marks the provisional name taken from the message,
which the model may still replace.
"""

import asyncio
import logging
import re
from dataclasses import dataclass

from ankaloop.llm import ChatConfig, create_llm_client

from .config import Config
from .events import EventBus
from .providers import resolve_provider
from .store import Store

logger = logging.getLogger(__name__)

PLACEHOLDER_TITLES = ("New thread", "Untitled")
MAX_TITLE_CHARS = 60
# What the model sees: the thread's first message, and the end of its answer
# (where the conclusion is) — never the whole turn.
FIRST_MESSAGE_CHARS = 1000
FIRST_ANSWER_CHARS = 600
# A title is cosmetic: never let it hold resources for long.
TITLE_TIMEOUT_SECONDS = 30.0
# The title itself is a handful of tokens, but max_tokens covers the model's
# reasoning too, and gateways still emit that at effort "none" (37–200 output
# tokens measured against the configured model). At 48 the reply was cut off
# inside the reasoning, content came back empty, and the thread kept its
# provisional name for good — so the budget has to fit both.
TITLE_MAX_TOKENS = 512

TITLE_PROMPT = """You name conversations for the sidebar of a coding assistant.

Reply with the title only: one line, at most 6 words, no quotes, no trailing \
punctuation, the same language the user writes in.

Name what the conversation is about: the work being done, the subject \
discussed, or the question being answered — not the fact that a question was \
asked, and never a detail the text does not contain. If the text is only a \
greeting or an acknowledgement with no work or subject in it, reply exactly \
{untitled}."""

# The model's own refusal: a conversation that is still only "hi" / "谢谢" has
# no subject to name, and a title like "Greeting" would be noise in the sidebar.
UNTITLED = "(untitled)"


def is_placeholder(title: str | None) -> bool:
    """True when ``title`` is still the name a thread was created with.

    A missing title counts too: there is nothing of the user's to keep.
    """
    return (title or "").strip() in PLACEHOLDER_TITLES or not (title or "").strip()


def clean_title(raw: str) -> str:
    """One line, no wrapping quotes, at most ``MAX_TITLE_CHARS`` characters."""
    text = " ".join((raw or "").split())
    text = text.strip("\"'`*_ ")
    text = re.sub(r"^(title|thread)\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    if len(text) > MAX_TITLE_CHARS:
        cut = text[:MAX_TITLE_CHARS]
        # Prefer a word boundary, unless that would throw away most of the title.
        space = cut.rfind(" ")
        if space > MAX_TITLE_CHARS // 2:
            cut = cut[:space]
        text = cut.rstrip(" ,.;:-")
    return text


def seeded_title(text: str) -> str:
    """A provisional name made from the user's own words, with no model call.

    The opening line of a message names it: the rest is the detail ("it loops
    on Safari", a log, a stack trace), and flattening it into one line would cut
    a sentence in half.
    """
    opening = next((line for line in (text or "").splitlines() if line.strip()), "")
    return clean_title(opening)


def title_messages(first_message: str, first_answer: str) -> list[dict]:
    """The (tiny) prompt a title is generated from."""
    parts = [
        "The user's message:",
        first_message[:FIRST_MESSAGE_CHARS],
        "",
        "How the assistant answered (excerpt):",
        first_answer[-FIRST_ANSWER_CHARS:],
    ]
    return [
        {"role": "system", "content": TITLE_PROMPT.format(untitled=UNTITLED)},
        {"role": "user", "content": "\n".join(parts)},
    ]


@dataclass(frozen=True)
class TitleSource:
    """What a title is generated from: the thread's first message, and the
    answer to its turn."""

    message: str
    answer: str


class TitleService:
    """Names threads with the LLM, off the turn's critical path.

    ``schedule`` runs :meth:`maybe_generate` as a background task when a turn
    completes; the LLM client is blocking, so the call goes to an executor.
    Every failure (no key, HTTP error, nonsense reply) leaves the title as it
    was and is logged at debug level: a missing title is cosmetic.
    """

    def __init__(self, config: Config, store: Store, bus: EventBus | None = None) -> None:
        self.config = config
        self.store = store
        # Publishes thread.titled so open clients rename the thread live.
        self.bus = bus
        self._tasks: set[asyncio.Task] = set()
        # Per thread: a rename landing while a generation runs must win.
        self._locks: dict[str, asyncio.Lock] = {}

    def schedule(self, thread_id: str) -> None:
        """Generate this thread's title in the background, if it needs one."""
        task = asyncio.create_task(self.maybe_generate(thread_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def seed(self, thread_id: str, text: str) -> str | None:
        """Name a still-unnamed thread from the user's message, without a model.

        A completion push is sent when a turn ends, and a first turn can fail,
        stall or be cancelled before any title is generated; without this the
        push reads "New thread". The message's own words become the provisional
        name — every message, whatever it says, because a sidebar entry that
        reads "hi" is more use than one that reads "New thread" — and
        ``titles_generated`` stays 0, so the model still replaces them (see
        :meth:`maybe_generate`).

        Only a thread's first message names it: a later message does not rename
        a thread, and a name the user set is never touched.
        """
        title = seeded_title(text)
        if not title:
            return None
        lock = self._locks.setdefault(thread_id, asyncio.Lock())
        async with lock:
            thread = self.store.get_thread(thread_id)
            if thread is None or thread.get("archived_at") is not None:
                return None
            if thread.get("titles_generated") or thread.get("title_seeded"):
                return None
            self.store.update_thread(thread_id, title=title, title_seeded=1)
        logger.info("seeded title for %s: %r", thread_id, title)
        await self._publish_title(thread_id, title)
        return title

    async def maybe_generate(self, thread_id: str) -> str | None:
        """Generate and save a title; returns it, or None when nothing changed."""
        lock = self._locks.setdefault(thread_id, asyncio.Lock())
        async with lock:
            source = self._source(thread_id)
            if source is None:
                return None
            try:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(self._complete, title_messages(source.message, source.answer)),
                    timeout=TITLE_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 — a title is cosmetic
                logger.debug("title generation failed for %s: %s", thread_id, exc)
                return None
            # Re-read after the await: the user may have renamed the thread,
            # or it may have been archived, while the model was answering.
            thread = self.store.get_thread(thread_id)
            if thread is None or thread.get("archived_at") is not None:
                return None
            # Renamed while the model was answering: that name is the user's.
            # The provisional one is the name this call replaces.
            if thread.get("titles_generated") or not (
                    thread.get("title_seeded") or is_placeholder(thread.get("title"))):
                return None
            if raw.strip().strip("\"'`*_ ").lower() == UNTITLED:
                # The model found no subject to name: the user's words stay, and
                # the thread is not asked again — it gets one prompt.
                self.store.update_thread(thread_id, titles_generated=1)
                logger.info("title declined for %s: keeping %r", thread_id, thread.get("title"))
                return None
            title = clean_title(raw)
            if not title:
                return None
            self.store.update_thread(thread_id, title=title, titles_generated=1, title_seeded=0)
            logger.info("titled %s: %r", thread_id, title)
            await self._publish_title(thread_id, title)
            return title

    async def _publish_title(self, thread_id: str, title: str) -> None:
        """Announce a new title so open clients rename the thread live."""
        if self.bus is None:
            return
        await self.bus.publish(
            thread_id=thread_id, turn_id=None, type="thread.titled",
            payload={"title": title},
        )

    def _source(self, thread_id: str) -> TitleSource | None:
        """The text to title from, or None when this thread must not be named.

        - a title that is already final (the user's, the model's, or a refusal):
          never touched;
        - no answer yet: the turn that would have answered failed, so the
          thread's one prompt is not spent; a later turn names it instead.
        """
        thread = self.store.get_thread(thread_id)
        if thread is None or thread.get("archived_at") is not None:
            logger.info("title skipped: thread is gone or archived (thread=%s)", thread_id)
            return None
        if thread.get("titles_generated"):
            logger.info("title skipped: the title is already final (thread=%s, title=%r)",
                        thread_id, thread.get("title"))
            return None
        # The thread's first message is its subject, whatever it says: what it
        # is about is the model's to read, not this code's to judge.
        messages = self.store.get_events(thread_id, types=["user.message"], limit=1)
        message = ""
        if messages:
            message = str((messages[0].get("payload") or {}).get("content") or "").strip()
        if not message:
            logger.info("title skipped: the thread has no message yet (thread=%s)", thread_id)
            return None
        # The answer to that message, for a message that says little on its
        # own. user.message carries no turn_id, so this is the thread's first
        # assistant.message.
        answers = self.store.get_events(thread_id, types=["assistant.message"], limit=1)
        answer = str((answers[0].get("payload") or {}).get("content") or "") if answers else ""
        if not answer:
            # The provisional name of a turn that has not answered yet: a
            # failed turn does not spend the thread's one prompt.
            logger.info("title skipped: the first turn has no answer yet (thread=%s, message=%r)",
                        thread_id, message)
            return None
        return TitleSource(message=message, answer=answer)

    def _complete(self, messages: list[dict]) -> str:
        """One non-streaming completion on the configured (cheapest) model."""
        provider = resolve_provider(self.store, None) or self.config.env_provider()
        api_type = provider.get("api_type") or "openai"
        base_url = provider.get("base_url") or None
        model = provider.get("model") or ""
        if not provider.get("api_key") or not model:
            return ""
        client = create_llm_client(
            ChatConfig(
                api_type=api_type,
                base_url=base_url,
                model=model,
                api_key=provider["api_key"],
                # A title is a summary, not a task: reasoning would only add
                # latency and tokens, and it never reaches the prompt anyway.
                # ``none`` is the cheapest setting, not a silent one — see
                # TITLE_MAX_TOKENS.
                reasoning_effort="none",
                request_timeout_seconds=TITLE_TIMEOUT_SECONDS,
            )
        )
        response = client.chat(messages=messages, max_tokens=TITLE_MAX_TOKENS)
        if not (response.content or "").strip():
            # Truncated inside the reasoning, or refused: the thread keeps the
            # name the message seeded, and nothing else says why.
            usage = response.usage
            logger.info("title completion was empty (stop_reason=%s, output_tokens=%s)",
                        response.stop_reason, getattr(usage, "output_tokens", None))
        return response.content or ""
