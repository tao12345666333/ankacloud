"""LLM thread titles: when a thread is named, and what is never overwritten.

The LLM is a stub client — no network. Everything else is real: the SQLite
store, the event log the title is built from, and the turn lifecycle.
"""

import asyncio

import pytest

from ankacloud.titles import UNTITLED

pytestmark = pytest.mark.asyncio


class StubTitles:
    """Stand-in for the LLM call of TitleService: records prompts, returns a title."""

    def __init__(self, title: str = "Fix flaky login redirect"):
        self.title = title
        self.prompts: list[list[dict]] = []

    def complete(self, messages, **_kwargs):
        self.prompts.append(messages)
        return self.title


@pytest.fixture
def titles(service, monkeypatch):
    stub = StubTitles()
    monkeypatch.setattr(service.titles, "_complete", stub.complete)
    return stub


async def _wait_for_titles(svc) -> None:
    # The turn is ready before its independent title task is scheduled. Let
    # that scheduling step run instead of taking an empty _tasks snapshot.
    for _ in range(100):
        if svc.titles._tasks:
            await asyncio.gather(*list(svc.titles._tasks), return_exceptions=True)
            return
        await asyncio.sleep(0)


async def _run_turn(svc, thread_id: str, frames: list[dict], text: str = "go") -> None:
    svc.runner.scripts.append(frames)
    await svc.send(thread_id, text)
    await asyncio.wait_for(svc._turn_tasks[thread_id], timeout=2)
    await _wait_for_titles(svc)


def _turn(text: str = "answer", turn_id: str = "turn-1") -> list[dict]:
    return [
        {"type": "start", "turn_id": turn_id},
        {"type": "chunk", "content": text},
        {"type": "complete", "turn_id": turn_id, "status": "completed"},
    ]


async def test_placeholder_thread_is_titled_from_first_turn(service, store, titles):
    thread = service.create_thread(title="New thread")
    assert store.get_thread(thread["id"])["titles_generated"] == 0
    await _run_turn(service, thread["id"], _turn(), "Fix the flaky login redirect")

    t = store.get_thread(thread["id"])
    assert t["title"] == "Fix flaky login redirect"
    assert t["titles_generated"] == 1
    # The prompt carries the message and the answer, not the streamed chunks.
    prompt = titles.prompts[0][1]["content"]
    assert prompt.startswith("The user's message:\nFix the flaky login redirect\n")
    assert "answer" in prompt
    events = [e for e in store.get_events(thread["id"]) if e["type"] == "thread.titled"]
    # Two publishes: the message seeded a provisional name as it arrived, then
    # the model replaced it with the final one.
    assert [e["payload"]["title"] for e in events] == [
        "Fix the flaky login redirect", "Fix flaky login redirect"]


async def test_user_title_is_never_overwritten(service, store, titles):
    created = service.create_thread(title="My own name")
    assert store.get_thread(created["id"])["titles_generated"] == 1
    await _run_turn(service, created["id"], _turn())
    assert store.get_thread(created["id"])["title"] == "My own name"
    assert titles.prompts == []

    # A thread titled by the LLM, then renamed by the user: the name sticks.
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn(), "Fix the flaky login redirect")
    service.rename_thread(thread["id"], "Renamed by hand")
    await _run_turn(service, thread["id"], _turn("second", "turn-2"), "Refactor the sandbox reconciler")
    assert store.get_thread(thread["id"])["title"] == "Renamed by hand"
    assert len(titles.prompts) == 1


async def test_title_is_generated_only_once(service, store, titles):
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn(), "Fix the flaky login redirect")
    named = store.get_thread(thread["id"])["title"]
    await _run_turn(service, thread["id"], _turn("again", "turn-2"), "Refactor the sandbox reconciler")
    # The later message neither re-seeds nor re-asks: the name is the thread's.
    assert len(titles.prompts) == 1
    assert store.get_thread(thread["id"])["title"] == named


async def test_a_greeting_is_named_like_any_other_message(service, store, titles):
    """Nothing here decides that "hi" has no subject: the model reads the
    message, whatever it says, and its answer names the thread."""
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn("Hi! How can I help you today?"), "hi")
    assert len(titles.prompts) == 1
    assert titles.prompts[0][1]["content"].startswith("The user's message:\nhi\n")
    assert store.get_thread(thread["id"])["titles_generated"] == 1


async def test_a_declined_title_keeps_the_words_and_is_not_asked_again(service, store, titles):
    """The model may decline a conversation with no subject yet. That is the
    thread's one prompt: the message's words stay, and later turns do not ask."""
    titles.title = UNTITLED
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn("Hi! How can I help you today?"), "hi")
    t = store.get_thread(thread["id"])
    assert t["title"] == "hi" and t["title_seeded"] == 1
    assert t["titles_generated"] == 1  # final: the model is not asked again
    assert len(titles.prompts) == 1

    await _run_turn(service, thread["id"], _turn("done", "turn-2"), "Fix the flaky login redirect")
    assert store.get_thread(thread["id"])["title"] == "hi"
    assert len(titles.prompts) == 1


async def test_a_failed_first_turn_does_not_spend_the_title_prompt(service, store, titles):
    """A turn that errors before answering has nothing to name from: the thread
    keeps the message's words and the next turn names it."""
    thread = service.create_thread(title="New thread")
    service.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "error", "error": "provider boom"},
    ])
    await service.send(thread["id"], "Refactor the memory API to per-thread scopes")
    await asyncio.wait_for(service._turn_tasks[thread["id"]], timeout=2)
    await _wait_for_titles(service)
    t = store.get_thread(thread["id"])
    assert t["title"] == "Refactor the memory API to per-thread scopes"
    assert t["title_seeded"] == 1 and t["titles_generated"] == 0
    assert titles.prompts == []


async def test_failed_generation_keeps_the_provisional_name(service, store, monkeypatch):
    """The model failing leaves the name the message seeded, not "New thread"."""
    def boom(messages, **kwargs):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(service.titles, "_complete", boom)
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn(), "Fix the flaky login redirect")
    t = store.get_thread(thread["id"])
    assert t["title"] == "Fix the flaky login redirect" and t["titles_generated"] == 0


async def test_an_empty_reply_keeps_the_provisional_name_and_names_it_later(service, store, titles):
    """A completion cut off inside the model's reasoning comes back empty. That
    is a failed call, not a refusal: the words stay and the next turn asks."""
    titles.title = ""
    thread = service.create_thread(title="New thread")
    await _run_turn(service, thread["id"], _turn(), "帮我看一下这个日志")
    t = store.get_thread(thread["id"])
    assert t["title"] == "帮我看一下这个日志" and t["title_seeded"] == 1
    assert t["titles_generated"] == 0

    titles.title = "日志错误分析"
    await _run_turn(service, thread["id"], _turn("done", "turn-2"), "and the tests?")
    t = store.get_thread(thread["id"])
    assert t["title"] == "日志错误分析" and t["titles_generated"] == 1
    assert len(titles.prompts) == 2
    # Both prompts carry the first message: the thread is named from its subject.
    assert all("帮我看一下这个日志" in p[1]["content"] for p in titles.prompts)


async def test_archived_thread_is_not_titled(service, store, titles):
    thread = service.create_thread(title="New thread")
    await service.archive(thread["id"])
    assert await service.titles.maybe_generate(thread["id"]) is None
    assert titles.prompts == []


async def test_a_failed_first_turn_keeps_the_message_and_names_it_on_the_next(service, store, titles):
    """The push at the end of a failed first turn reads the user's words, not
    "New thread"; the next turn asks the model once the thread has an answer."""
    thread = service.create_thread(title="New thread", notify_on_complete=True)
    await _run_turn(service, thread["id"],
                    [{"type": "start", "turn_id": "turn-1"}, {"type": "error", "error": "boom"}],
                    "Fix the flaky login redirect")
    t = store.get_thread(thread["id"])
    assert t["title"] == "Fix the flaky login redirect"
    assert t["title_seeded"] == 1 and t["titles_generated"] == 0
    # A failed turn has no answer to name from, so no prompt was sent.
    assert titles.prompts == []

    # The next turn completes, so the model names the thread from the same
    # message, with that answer.
    await _run_turn(service, thread["id"], _turn("fixed it", "turn-2"), "and the tests?")
    t = store.get_thread(thread["id"])
    assert t["title"] == "Fix flaky login redirect"
    assert t["titles_generated"] == 1 and t["title_seeded"] == 0
    assert len(titles.prompts) == 1
    assert "Fix the flaky login redirect" in titles.prompts[0][1]["content"]
    assert "fixed it" in titles.prompts[0][1]["content"]


async def test_a_multiline_message_names_the_thread_by_its_first_line(service, store, titles):
    """A message opens with the task and continues with its details: the name
    is the opening, not the details cut mid-sentence."""
    thread = service.create_thread(title="New thread")
    # The turn is left running: seed() has named the thread before it starts.
    service.runner.scripts.append([{"type": "start", "turn_id": "turn-1"}])
    await service.send(thread["id"], "fix the login redirect\n\nit loops on Safari\nsee #42")
    assert store.get_thread(thread["id"])["title"] == "fix the login redirect"
    await asyncio.wait_for(service._turn_tasks[thread["id"]], timeout=2)
    await _wait_for_titles(service)


@pytest.mark.parametrize("text", ["hi", "谢谢", "看看 hacknews 热榜", "帮我看一下这个日志",
                                  "what can you do for me today"])
async def test_every_first_message_becomes_the_sidebar_title(service, store, titles, text):
    """The message's words stand in as the name whatever they say — a greeting,
    a question, an instruction — so the sidebar never shows "New thread"."""
    thread = service.create_thread(title="New thread")
    service.runner.scripts.append([{"type": "start", "turn_id": "turn-1"}])
    await service.send(thread["id"], text)
    t = store.get_thread(thread["id"])
    assert t["title"] == text and t["title_seeded"] == 1
    await asyncio.wait_for(service._turn_tasks[thread["id"]], timeout=2)
    await _wait_for_titles(service)


async def test_a_skipped_source_says_which_branch_skipped_it(service, store, caplog):
    """A thread that keeps "New thread" is a bug someone has to find: the reason
    is logged at INFO, where the default configuration shows it."""
    thread = service.create_thread(title="New thread")
    with caplog.at_level("INFO", logger="ankacloud.titles"):
        assert await service.titles.maybe_generate(thread["id"]) is None
    assert "title skipped: the thread has no message yet" in caplog.text
    assert thread["id"] in caplog.text
    assert all(r.levelname == "INFO" for r in caplog.records)


async def test_the_skip_reason_logs_the_final_title_and_the_archive(service, store, titles, caplog):
    named = service.create_thread(title="New thread")
    await _run_turn(service, named["id"], _turn(), "Fix the flaky login redirect")
    with caplog.at_level("INFO", logger="ankacloud.titles"):
        assert await service.titles.maybe_generate(named["id"]) is None
    assert "title skipped: the title is already final" in caplog.text

    archived = service.create_thread(title="New thread")
    await service.archive(archived["id"])
    caplog.clear()
    with caplog.at_level("INFO", logger="ankacloud.titles"):
        assert await service.titles.maybe_generate(archived["id"]) is None
    assert "title skipped: thread is gone or archived" in caplog.text
