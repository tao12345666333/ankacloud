"""Memory dreamer: consolidation loop, config-dir alignment, archive trigger.

All LLM access goes through a stub client — no network. The real gating /
locking / state logic exercised here is ankaloop's ``MemoryDreamer``
machinery via :class:`ankacloud.memory.dreamer.ConfigDirMemoryDreamer`.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from ankaloop.memory import MemoryStore, get_memory_manager, reset_memory_manager
from ankaloop.memory_dream import (
    DreamRunResult,
    DREAM_MIN_INTERVAL_SECONDS,
    DREAM_MIN_NEW_EVENTS,
)

pytestmark = pytest.mark.asyncio

DREAM_REPLY = "# Consolidated\n\n- 用户偏好 Rust"


class StubClient:
    """LLM client double: records chat() calls, returns a canned reply."""

    def __init__(self, reply: str = DREAM_REPLY):
        self.reply = reply
        self.calls: list[list[dict]] = []

    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(content=self.reply)


class FakeDreamer:
    def __init__(self, result=None):
        self.result = result or DreamRunResult(ran=True, updated=True, reason="updated")
        self.runs = 0

    def run_once(self):
        self.runs += 1
        return self.result


class ArchiveRunner:
    """Minimal runner double: archive() only uses backup_session and kill."""

    def __init__(self, store):
        self.store = store

    async def backup_session(self, thread):
        return None

    async def kill(self, thread):
        self.store.update_thread(thread["id"], sandbox_state="killed")


def seed_events(memory_dir, n=12, prefix="event"):
    store = MemoryStore(memory_dir)
    for i in range(n):
        store.append_history(f"{prefix} {i}", session_id=f"t-{i}", tags=["turn"])
    return store


@pytest.fixture
def aligned_manager(config, monkeypatch):
    """Global ankaloop memory manager pointed at the test config dir."""
    import ankaloop.memory as ankaloop_memory

    monkeypatch.setattr(ankaloop_memory, "CONFIG_DIR", Path(config.config_dir))
    reset_memory_manager()
    yield get_memory_manager()
    reset_memory_manager()


# -- ConfigDirMemoryDreamer (integration: real dreamer machinery) ----------


async def test_dream_writes_config_dir_memory(config, aligned_manager):
    """A pass consolidates user-scope events into ANKACLOUD_CONFIG_DIR/memory."""
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer, MemoryDreamerLoop

    memory_dir = Path(config.config_dir) / "memory"
    for i in range(12):
        aligned_manager.append_history(f"讨论结论 {i}", session_id=f"t-{i}", scope="user")

    # Default memory_dir (proves config-dir alignment), stub client so no
    # network happens even when OR_KEY is present in the environment.
    loop = MemoryDreamerLoop(
        config,
        dreamer_factory=lambda forced: ConfigDirMemoryDreamer(
            Path(config.config_dir) / "memory", client=StubClient()
        ),
    )
    assert loop.memory_dir == Path(config.config_dir) / "memory"
    result = loop.dream_once()

    assert (result.updated, result.reason) == (True, "updated")
    assert "# Consolidated" in (memory_dir / "MEMORY.md").read_text(encoding="utf-8")
    # Same source of truth the memory API reads from.
    assert "Consolidated" in aligned_manager.read_long_term(scope="user")
    # State advanced past all seeded events and the lock was released.
    state = json.loads((memory_dir / "dream_state.json").read_text(encoding="utf-8"))
    assert state["last_event_id"] == 12
    assert not (memory_dir / "dream.lock").exists()


async def test_run_once_respects_dream_lock(tmp_path):
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer

    memory_dir = tmp_path / "memory"
    seed_events(memory_dir)
    (memory_dir / "dream.lock").write_text(str(time.time()), encoding="utf-8")

    client = StubClient()
    dreamer = ConfigDirMemoryDreamer(
        memory_dir, client=client, min_interval_seconds=0, min_new_events=1
    )
    result = dreamer.run_once()

    assert (result.ran, result.reason) == (False, "locked")
    assert client.calls == []  # LLM never contacted
    assert not (memory_dir / "MEMORY.md").exists()


async def test_run_once_gates(tmp_path):
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer

    memory_dir = tmp_path / "memory"
    seed_events(memory_dir, n=5)
    client_a = StubClient()
    dreamer = ConfigDirMemoryDreamer(
        memory_dir, client=client_a, min_interval_seconds=0, min_new_events=10
    )
    assert dreamer.run_once().reason == "not_enough_new_events"
    assert client_a.calls == []  # gated out before any LLM call

    seed_events(memory_dir, n=7, prefix="more")  # 12 total now
    client = StubClient()
    dreamer = ConfigDirMemoryDreamer(
        memory_dir, client=client, min_interval_seconds=DREAM_MIN_INTERVAL_SECONDS
    )
    assert dreamer.run_once().updated is True
    # Second pass right away: even with fresh events, gated by the internal
    # min interval (the new-events gate fires first only when there is
    # nothing new, so seed enough to reach the interval gate).
    seed_events(memory_dir, n=11, prefix="even more")
    assert dreamer.run_once().reason == "too_soon"
    assert len(client.calls) == 1  # still just the one successful pass
    # An archive-triggered (forced) dreamer bypasses the interval gate and
    # consolidates those events now.
    forced = ConfigDirMemoryDreamer(
        memory_dir, client=client, min_interval_seconds=0, min_new_events=1
    )
    assert forced.run_once().updated is True
    assert len(client.calls) == 2
    # ... but still no-ops when there is nothing new to consolidate. With
    # paged fetching an empty backlog is "no_events" (the old newest-window
    # fetch misreported this case as "not_enough_new_events").
    assert forced.run_once().reason == "no_events"
    assert len(client.calls) == 2  # gated out before any LLM call


async def test_run_once_pages_backlog_beyond_window(tmp_path):
    """Port regression (upstream 0.18.1): a backlog larger than
    DREAM_MAX_EVENTS must be consolidated batch by batch with the cursor
    advancing only over consolidated batches. The old newest-window fetch
    jumped the cursor past unconsolidated events, silently dropping them.
    """
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer

    memory_dir = tmp_path / "memory"
    store = MemoryStore(memory_dir)
    for i in range(1, 91):
        marker = f"OLD-{i:02d} " if i <= 10 else ""
        store.append_history(f"event-{i:03d}: {marker}content {i}", session_id=f"t-{i}")
    client = StubClient()
    dreamer = ConfigDirMemoryDreamer(
        memory_dir, client=client, min_interval_seconds=0, min_new_events=1
    )

    result = dreamer.run_once()

    assert (result.ran, result.updated) == (True, True)
    state = json.loads((memory_dir / "dream_state.json").read_text())
    assert state["last_event_id"] == 90  # advanced only over real data
    prompts = "\n".join(m[1]["content"] for m in client.calls)
    assert "OLD-01" in prompts and "OLD-10" in prompts  # oldest events reached the LLM
    assert (memory_dir / "MEMORY.md").read_text(encoding="utf-8").startswith("#")
    assert not (memory_dir / "dream.lock").exists()


async def test_run_once_reports_llm_error_instead_of_raising(tmp_path):
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer

    class ExplodingClient:
        def chat(self, messages, **kwargs):
            raise RuntimeError("provider down")

    memory_dir = tmp_path / "memory"
    seed_events(memory_dir)
    dreamer = ConfigDirMemoryDreamer(
        memory_dir, client=ExplodingClient(), min_interval_seconds=0, min_new_events=1
    )
    result = dreamer.run_once()
    assert (result.ran, result.reason) == (True, "error")
    assert not (memory_dir / "dream.lock").exists()  # lock released


# -- MemoryDreamerLoop ------------------------------------------------------


async def test_loop_disabled_via_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DREAM_INTERVAL_MINUTES", "0")
    from ankacloud.config import Config
    from ankacloud.memory.dreamer import MemoryDreamerLoop

    config = Config()
    config.config_dir = str(tmp_path / "cfg")
    calls: list[bool] = []
    loop = MemoryDreamerLoop(config, dreamer_factory=lambda forced: calls.append(forced))
    await asyncio.wait_for(loop.run_forever(), timeout=1)
    assert calls == []


async def test_loop_runs_on_interval_and_wakes_on_archive(config):
    from ankacloud.memory.dreamer import MemoryDreamerLoop

    dreamer = FakeDreamer()
    calls: list[bool] = []

    def factory(forced):
        calls.append(forced)
        return dreamer

    # 0.0005 min = 0.03s between ticks.
    loop = MemoryDreamerLoop(config, interval_minutes=0.0005, dreamer_factory=factory)
    task = asyncio.create_task(loop.run_forever())
    try:
        await asyncio.sleep(0.1)
        assert dreamer.runs >= 1
        assert calls[0] is False  # interval-triggered pass is not "forced"

        loop.request_dream()  # what ThreadService.archive() calls
        await asyncio.sleep(0.1)
        assert True in calls
        assert dreamer.runs >= 2
    finally:
        task.cancel()


async def test_loop_survives_dreamer_failure(config):
    from ankacloud.memory.dreamer import MemoryDreamerLoop

    dreamer = FakeDreamer()
    state = {"n": 0}

    def factory(forced):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("boom")
        return dreamer

    loop = MemoryDreamerLoop(config, interval_minutes=0.0005, dreamer_factory=factory)
    task = asyncio.create_task(loop.run_forever())
    try:
        await asyncio.sleep(0.2)
        assert dreamer.runs >= 1  # a later tick ran after the failed one
    finally:
        task.cancel()


async def test_default_factory_skips_without_llm_key(config):
    from ankacloud.memory.dreamer import MemoryDreamerLoop

    config.llm_api_key = ""
    loop = MemoryDreamerLoop(config)
    assert loop.dream_once() is None


async def test_default_dreamer_factory_bypasses_gates_when_forced(config, monkeypatch):
    """Pin the real factory: archive-triggered passes must bypass the
    interval/new-events gates. A regression here (e.g. always passing
    DREAM_MIN_INTERVAL_SECONDS) would break the archive trigger in
    production while every factory-independent test still passes.
    """
    from ankacloud.memory import dreamer as dreamer_mod

    config.llm_api_key = "stub-key"  # noqa: stubbed client below, no network
    monkeypatch.setattr(dreamer_mod, "create_llm_client", lambda cfg: StubClient())
    loop = dreamer_mod.MemoryDreamerLoop(config)

    forced = loop._default_dreamer(True)
    assert (forced.min_interval_seconds, forced.min_new_events) == (0, 1)
    periodic = loop._default_dreamer(False)
    assert (periodic.min_interval_seconds, periodic.min_new_events) == (
        DREAM_MIN_INTERVAL_SECONDS, DREAM_MIN_NEW_EVENTS,
    )
    assert periodic is not forced  # fresh instance per pass, no shared state


def _global_provider(store, **over):
    model_row = {"model": "gpt-global", "is_default": True}
    for key in ("context_window", "output_limit", "reasoning_effort"):
        if key in over:
            model_row[key] = over.pop(key)
    fields = dict(
        name="global", api_type="openai", base_url="https://llm.example/v1",
        api_key="provider-key", is_default=True, provider_id="prov-global-1",
        models=[model_row],
    )
    fields.update(over)
    return store.create_provider(**fields)


async def test_default_factory_uses_global_default_provider(config, store, monkeypatch):
    """The dreamer resolves the provider table like the home agent and
    sandboxes: a global default provider (web-configured) is enough, with no
    OR_* env key at all."""
    from ankacloud.memory import dreamer as dreamer_mod

    config.llm_api_key = ""
    seen = []
    monkeypatch.setattr(dreamer_mod, "create_llm_client",
                        lambda cfg: seen.append(cfg) or StubClient())
    _global_provider(store)

    dreamer = dreamer_mod.MemoryDreamerLoop(config, store=store)._default_dreamer(False)

    assert dreamer is not None
    assert (seen[0].api_type, seen[0].base_url, seen[0].model, seen[0].api_key) == (
        "openai", "https://llm.example/v1", "gpt-global", "provider-key",
    )


async def test_default_factory_falls_back_to_env_without_provider(config, store, monkeypatch):
    """No provider row: OR_* remains a pure fallback, as for the home agent."""
    from ankacloud.memory import dreamer as dreamer_mod

    config.llm_api_key = "env-key"
    seen = []
    monkeypatch.setattr(dreamer_mod, "create_llm_client",
                        lambda cfg: seen.append(cfg) or StubClient())

    dreamer = dreamer_mod.MemoryDreamerLoop(config, store=store)._default_dreamer(False)

    assert dreamer is not None
    assert (seen[0].model, seen[0].api_key) == (config.llm_model, "env-key")
    assert seen[0].reasoning_effort == config.llm_reasoning_effort


async def test_default_factory_reasoning_effort_follows_provider(config, store, monkeypatch):
    """The provider's effort wins over ANKA_REASONING_EFFORT; a provider row
    without one keeps the env level, like the home agent and sandboxes."""
    from ankacloud.memory import dreamer as dreamer_mod

    config.llm_api_key = ""
    config.llm_reasoning_effort = "high"
    seen = []
    monkeypatch.setattr(dreamer_mod, "create_llm_client",
                        lambda cfg: seen.append(cfg) or StubClient())
    provider = _global_provider(store, reasoning_effort="low")

    dreamer_mod.MemoryDreamerLoop(config, store=store)._default_dreamer(False)
    assert seen[0].reasoning_effort == "low"

    default_mid = provider["models"][0]["id"]
    row = store.get_provider_model(default_mid)[1]
    store.update_provider(provider["id"], models=[{**row, "reasoning_effort": None}])
    dreamer_mod.MemoryDreamerLoop(config, store=store)._default_dreamer(False)
    assert seen[1].reasoning_effort == "high"


# -- Archive trigger wiring -------------------------------------------------


async def test_archive_requests_dream(config, store):
    from ankacloud.events import EventBus
    from ankacloud.threads import ThreadService

    class RecordingDreamer:
        def __init__(self):
            self.requested = 0

        def request_dream(self):
            self.requested += 1

    dreamer = RecordingDreamer()
    svc = ThreadService(config, store, EventBus(store), ArchiveRunner(store), dreamer=dreamer)
    thread = svc.create_thread(title="t")
    await svc.archive(thread["id"])
    assert dreamer.requested == 1
    assert store.get_thread(thread["id"])["archived_at"] is not None


async def test_archive_triggers_real_consolidation(config, store):
    """End-to-end: archive -> wake -> dream pass writes MEMORY.md (no network)."""
    from ankacloud.events import EventBus
    from ankacloud.memory.dreamer import ConfigDirMemoryDreamer, MemoryDreamerLoop
    from ankacloud.threads import ThreadService

    memory_dir = Path(config.config_dir) / "memory"
    seed_events(memory_dir, n=1, prefix="归档前的最终结论：选择 SQLite")
    client = StubClient()

    def factory(forced):
        return ConfigDirMemoryDreamer(
            memory_dir, client=client, min_interval_seconds=0, min_new_events=1
        )

    loop = MemoryDreamerLoop(config, interval_minutes=3600, dreamer_factory=factory)
    svc = ThreadService(config, store, EventBus(store), ArchiveRunner(store), dreamer=loop)
    thread = svc.create_thread(title="t")
    task = asyncio.create_task(loop.run_forever())
    try:
        await svc.archive(thread["id"])
        memory_file = memory_dir / "MEMORY.md"
        for _ in range(50):
            if memory_file.exists():
                break
            await asyncio.sleep(0.02)
        assert "# Consolidated" in memory_file.read_text(encoding="utf-8")
    finally:
        task.cancel()
    assert client.calls, "archive wake-up must reach the dreamer"

async def test_loop_factory_keeps_sandbox_events_out_of_consolidation(config, store, monkeypatch):
    """Wiring check: the loop's real factory must carry the thread registry
    into the dreamer, or a sandbox's history appends get folded into the
    global MEMORY.md."""
    from ankacloud.memory import dreamer as dreamer_mod

    thread = store.create_thread(title="t", origin="web", thread_id="t-sandbox")
    memory_dir = Path(config.config_dir) / "memory"
    mem = MemoryStore(memory_dir)
    mem.append_history("human event from telegram", session_id="telegram", tags=[])
    mem.append_history("sandbox text", session_id=thread["id"], tags=[])

    config.llm_api_key = "stub-key"  # noqa: stubbed client below, no network
    client = StubClient()
    monkeypatch.setattr(dreamer_mod, "create_llm_client", lambda cfg: client)
    loop = dreamer_mod.MemoryDreamerLoop(config, store=store)
    dreamer = loop._default_dreamer(True)
    assert dreamer is not None
    assert dreamer.run_once().updated is True
    prompt = client.calls[0][-1]["content"]
    assert "human event from telegram" in prompt
    assert "sandbox text" not in prompt
