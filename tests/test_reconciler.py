import asyncio

from conftest import FakeRunner

from ankacloud.reconciler import Reconciler
from ankacloud.store import now


def make_reconciler(config, store, runner=None):
    return Reconciler(config, store, runner or FakeRunner(store))


def seed(store, tid, *, sandbox_state, agent_state="idle", sandbox_id="sbx-x",
         age_s=0, archived_at=None):
    store.create_thread(thread_id=tid, title=tid, origin="web")
    fields = {"sandbox_id": sandbox_id, "sandbox_state": sandbox_state,
              "agent_state": agent_state, "last_active_at": now() - age_s}
    if archived_at is not None:
        fields["archived_at"] = archived_at
    store.update_thread(tid, **fields)
    return store.get_thread(tid)


async def test_running_turn_gets_timeout_extended(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-run", sandbox_state="running", agent_state="running", age_s=0)
    stats = await r.tick()
    assert stats == {"paused": 0, "killed": 0, "extended": 1, "rotated": 0, "orphaned": 0}
    t = store.get_thread("t-run")
    assert t["sandbox_state"] == "running" and t["sandbox_id"] == "sbx-x"


async def test_idle_running_sandbox_gets_paused(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-idle", sandbox_state="running", age_s=11 * 60)
    stats = await r.tick()
    assert stats["paused"] == 1
    assert store.get_thread("t-idle")["sandbox_state"] == "paused"


async def test_freshly_idle_sandbox_is_left_alone(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-recent", sandbox_state="running", age_s=5 * 60)
    stats = await r.tick()
    assert stats == {"paused": 0, "killed": 0, "extended": 0, "rotated": 0, "orphaned": 0}
    assert store.get_thread("t-recent")["sandbox_state"] == "running"


async def test_reconciler_honors_idle_pause_env_override(config, store, monkeypatch):
    monkeypatch.setenv("IDLE_PAUSE_MINUTES", "30")
    r = make_reconciler(config, store)
    seed(store, "t-idle", sandbox_state="running", age_s=15 * 60)
    seed(store, "t-old-idle", sandbox_state="running", age_s=31 * 60)

    stats = await r.tick()

    assert stats["paused"] == 1
    assert store.get_thread("t-idle")["sandbox_state"] == "running"
    assert store.get_thread("t-old-idle")["sandbox_state"] == "paused"


async def test_old_paused_sandbox_is_killed_without_connect(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-old", sandbox_state="paused", age_s=25 * 3600)
    stats = await r.tick()
    assert stats["killed"] == 1
    t = store.get_thread("t-old")
    assert t["sandbox_state"] == "killed" and t["sandbox_id"] is None


async def test_recent_paused_sandbox_is_kept(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-paused", sandbox_state="paused", age_s=1 * 3600)
    stats = await r.tick()
    assert stats["killed"] == 0
    assert store.get_thread("t-paused")["sandbox_state"] == "paused"


async def test_archived_thread_leaked_sandbox_is_killed(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-arch", sandbox_state="running", archived_at=now())
    stats = await r.tick()
    assert stats["killed"] == 1
    t = store.get_thread("t-arch")
    assert t["sandbox_state"] == "killed" and t["sandbox_id"] is None


async def test_thread_without_sandbox_is_skipped(config, store):
    r = make_reconciler(config, store)
    seed(store, "t-none", sandbox_state="none", sandbox_id=None)
    seed(store, "t-dead", sandbox_state="killed", sandbox_id=None, age_s=99 * 3600)
    stats = await r.tick()
    assert stats == {"paused": 0, "killed": 0, "extended": 0, "rotated": 0, "orphaned": 0}


async def test_tick_survives_runner_failure(config, store):
    runner = FakeRunner(store)

    async def boom(thread):
        raise RuntimeError("provider down")

    runner.pause = boom  # type: ignore[method-assign]
    r = make_reconciler(config, store, runner)
    seed(store, "t-boom", sandbox_state="running", age_s=30 * 60)
    seed(store, "t-fine", sandbox_state="paused", age_s=25 * 3600)
    stats = await r.tick()
    # the failing thread is logged and skipped, the next one still gets served
    assert stats["killed"] == 1
    assert store.get_thread("t-fine")["sandbox_state"] == "killed"


class EnumerableProviders:
    """Stands in for SandboxProviderService's account-wide listing."""

    def __init__(self, provider):
        self.provider = provider

    def enumerable_providers(self):
        return [self.provider]


class OrphanProvider:
    kind = "luxor"

    def __init__(self, orphans):
        self.orphans = orphans
        self.listed: list[tuple[set[str], float]] = []
        self.killed: list[list[str]] = []

    async def list_unreferenced(self, referenced, *, min_age):
        self.listed.append((set(referenced), min_age))
        return self.orphans

    async def kill_all(self, sandbox_ids):
        self.killed.append(list(sandbox_ids))
        return len(sandbox_ids)


async def test_orphan_sweep_kills_sandboxes_no_thread_points_at(config, store):
    """A sandbox whose thread row is gone bills until someone finds it."""
    provider = OrphanProvider(["sbx-orphan"])
    runner = FakeRunner(store)
    runner.providers = EnumerableProviders(provider)
    r = make_reconciler(config, store, runner)
    seed(store, "t-live", sandbox_state="running", age_s=0)

    stats = await r.tick()

    assert stats["orphaned"] == 1
    assert provider.killed == [["sbx-orphan"]]
    referenced, min_age = provider.listed[0]
    assert referenced == {"sbx-x"} and min_age > 0


async def test_orphan_sweep_leaves_referenced_and_young_sandboxes_alone(config, store):
    provider = OrphanProvider([])
    runner = FakeRunner(store)
    runner.providers = EnumerableProviders(provider)
    r = make_reconciler(config, store, runner)
    seed(store, "t-live", sandbox_state="running", age_s=0)

    stats = await r.tick()

    assert stats["orphaned"] == 0
    assert provider.killed == []


async def test_orphan_sweep_runs_at_most_every_sweep_interval(config, store):
    provider = OrphanProvider([])
    runner = FakeRunner(store)
    runner.providers = EnumerableProviders(provider)
    r = make_reconciler(config, store, runner)

    await r.tick()
    await r.tick()

    assert len(provider.listed) == 1


async def test_orphan_sweep_survives_a_listing_failure(config, store):
    class Broken(OrphanProvider):
        async def list_unreferenced(self, referenced, *, min_age):
            raise RuntimeError("api down")

    runner = FakeRunner(store)
    runner.providers = EnumerableProviders(Broken([]))
    r = make_reconciler(config, store, runner)
    seed(store, "t-idle", sandbox_state="running", age_s=11 * 60)

    stats = await r.tick()

    assert stats["orphaned"] == 0 and stats["paused"] == 1


async def test_run_forever_keeps_ticking(config, store):
    r = make_reconciler(config, store)
    r.interval = 0.05
    seed(store, "t-idle", sandbox_state="running", age_s=11 * 60)
    task = asyncio.create_task(r.run_forever())
    await asyncio.sleep(0.2)
    task.cancel()
    assert store.get_thread("t-idle")["sandbox_state"] == "paused"


async def test_a_provider_added_after_startup_is_picked_up(config, store):
    """A UI-only install has no provider row at boot.

    Ending the loop when the check first fails left such an install with no
    reconciler until a restart: idle sandboxes never paused and the orphan
    sweep never ran. The loop must keep waiting for the first provider.
    """

    class LateProviders:
        available_flag = False

        def available(self):
            return self.available_flag

    r = make_reconciler(config, store)
    late = LateProviders()
    r.runner.providers = late
    r.interval = 0.05
    seed(store, "t-idle", sandbox_state="running", age_s=11 * 60)

    task = asyncio.create_task(r.run_forever())
    await asyncio.sleep(0.12)
    assert store.get_thread("t-idle")["sandbox_state"] == "running"

    late.available_flag = True
    await asyncio.sleep(0.15)
    task.cancel()

    assert store.get_thread("t-idle")["sandbox_state"] == "paused"


async def test_timeout_extension_failure_never_kills_a_live_sandbox(config, store):
    """Regression: a failed set_timeout let the sandbox's own 600s TTL reap it.

    Every turn extends the timeout first; if that call raises, the turn was
    lost (``agent_state`` stays "running", no terminal event) and the thread
    then sat idle for 10+ minutes and was paused with the work gone.
    """
    r = make_reconciler(config, store)
    seed(store, "t-live", sandbox_state="running", agent_state="running", age_s=0)

    async def boom(thread):
        raise TimeoutError("read timeout")

    r.runner.extend_timeout = boom
    stats = await r.tick()

    assert stats["extended"] == 0
    t = store.get_thread("t-live")
    assert t["sandbox_state"] == "running" and t["sandbox_id"] == "sbx-x"
    assert t["agent_state"] == "idle"  # not busy any more, so the next tick may pause it
