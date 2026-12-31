"""Periodic sandbox lifecycle maintenance — the DESIGN.md "reconciler".

Every tick, per thread with a sandbox:
- turn running:        extend the sandbox timeout so long turns are not reaped
- idle, sandbox up:    pause once idle for ``IDLE_PAUSE_MINUTES`` (keeps the
                       session warm; resume is automatic on the next message);
                       a provider without the ``pause`` capability is killed
                       instead (Luxor: a paused VM keeps its memory checkpoint)
- sandbox paused:      kill after ``PAUSED_KILL_HOURS`` — paused snapshots
                       still cost money, and the per-turn ``session_backup``
                       already persisted, so a later message recreates the
                       sandbox and restores the session from the control plane

Once a tick, per configured account: terminate every sandbox this control
plane's instance owns that no thread points at (``ORPHAN_SWEEP_SECONDS``). A
thread row can go missing — an archived thread whose kill failed, a create
whose ``_update`` never landed, a database restored from a backup — and such a
sandbox is invisible to the per-thread loop below. Providers tag the sandboxes
they create with the control plane's instance id (see ``instance.py``) and
only return those in ``list_unreferenced``, so a temporary control plane
sharing the same provider account cannot sweep another instance's sandboxes
(legacy untagged sandboxes are left alone). Providers that cannot enumerate
their sandboxes (E2B: its sandboxes carry their own TTL) are skipped.

The timing settings come from ``sandbox/settings.py`` (Web UI first, env
second), so changing them in the Web UI applies on the next tick.
- archived thread:     kill any sandbox that leaked past ``archive()`` (best
                       effort; archive normally kills synchronously)

Kills go through ``runner.kill_id`` which never resumes the sandbox first.
"""

import asyncio
import logging
import os

from .config import Config
from .runner import AgentRunner
from .sandbox.settings import SandboxSettings
from .store import Store, now

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60

#: How often the instance-scoped orphan sweep runs. It lists every sandbox of
#: every configured account, so it does not need to run every minute.
ORPHAN_SWEEP_SECONDS = 600

#: The sweep leaves a sandbox this young alone: a create that has not yet
#: recorded its ``sandbox_id`` on the thread is indistinguishable from an
#: orphan, and killing it would fail the turn that is starting.
ORPHAN_GRACE_SECONDS = 900


class Reconciler:
    def __init__(self, config: Config, store: Store, runner: AgentRunner,
                 interval: float = INTERVAL_SECONDS,
                 threads: "ThreadService | None" = None) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        self.interval = interval
        # When present, each tick also recovers turns orphaned by a control
        # -plane restart (see ThreadService.sweep_interrupted_turns).
        self.threads = threads
        self.settings = SandboxSettings(store, os.environ.get)
        # Monotonic time of the last orphan sweep; None = never ran.
        self._swept_at: float | None = None

    def _provider_available(self) -> bool:
        providers = getattr(self.runner, "providers", None)
        if providers is None:
            return bool(self.config.e2b_api_key)
        return providers.available()

    async def run_forever(self) -> None:
        """Tick forever, waiting for a provider to become usable.

        The availability check must not end the loop: on an install configured
        entirely through the Web UI there is no provider when the process
        starts and the first one is added minutes later. Ending here would
        leave that install with no reconciler until a restart — no idle pause,
        no orphan sweep, no token rotation.
        """
        waiting = False
        while True:
            await asyncio.sleep(self.interval)
            if not self._provider_available():
                if not waiting:
                    logger.info("reconciler waiting: no usable sandbox provider is configured yet")
                    waiting = True
                continue
            waiting = False
            try:
                await self.tick()
            except Exception:
                logger.exception("reconciler tick failed")

    async def tick(self) -> dict[str, int]:
        stats = {"paused": 0, "killed": 0, "extended": 0, "orphaned": 0}
        if self.threads is not None:
            try:
                stats["recovered"] = await self.threads.sweep_interrupted_turns()
            except Exception:
                logger.exception("interrupted-turn sweep failed")
        ts = now()
        threads, _total = self.store.list_threads(include_archived=True, limit=100_000)
        try:
            stats["rotated"] = await self._rotate_tokens(threads)
        except Exception:
            logger.exception("github token rotation failed")
        for t in threads:
            if not t.get("sandbox_id"):
                continue
            state = t.get("sandbox_state")
            idle_for = ts - (t.get("last_active_at") or 0)
            try:
                if t.get("archived_at") is not None:
                    await self.runner.kill_id(t)
                    stats["killed"] += 1
                elif state == "paused":
                    if idle_for >= self.settings.paused_kill_hours * 3600:
                        await self.runner.kill_id(t)
                        stats["killed"] += 1
                elif state == "running":
                    if t.get("agent_state") in ("running", "cancelling"):
                        try:
                            await self.runner.extend_timeout(t)
                        except Exception as exc:
                            # The turn's stream died (e.g. a read timeout) but the
                            # sandbox is still alive and may still be working.
                            # Leaving agent_state "running" would keep extending
                            # a sandbox with no observable turn; letting the next
                            # tick pause it would destroy the work. Mark the
                            # thread idle instead: its own TTL still applies.
                            logger.warning("extend_timeout failed for %s: %r", t["id"], exc)
                            self.store.update_thread(t["id"], agent_state="idle")
                            continue
                        stats["extended"] += 1
                    elif idle_for >= self.settings.idle_pause_minutes * 60:
                        if await self.runner.can_pause(t):
                            await self.runner.pause(t)
                            stats["paused"] += 1
                        else:
                            # No pause: drop the sandbox and let the next
                            # message recreate it from the session backup.
                            await self.runner.kill_id(t)
                            stats["killed"] += 1
                elif state not in ("killed", "none"):
                    # A row in a state this loop does not maintain (a create
                    # interrupted between the provider call and the update,
                    # say) would otherwise keep its sandbox alive forever.
                    if idle_for >= self.settings.idle_pause_minutes * 60:
                        await self.runner.kill_id(t)
                        stats["killed"] += 1
            except Exception as exc:
                logger.warning(
                    "reconciler: %s failed for %s (state=%s): %r",
                    "pause" if state == "running" else "maintain", t["id"], state, exc,
                )
        stats["orphaned"] = await self._sweep_orphans()
        return stats

    async def _sweep_orphans(self) -> int:
        """Terminate sandboxes no thread points at; returns how many.

        Skipped for a runner with no provider service (the test double, an
        older wiring): only a provider service can enumerate accounts.
        """
        providers = getattr(self.runner, "providers", None)
        enumerable = getattr(providers, "enumerable_providers", None)
        if enumerable is None:
            return 0
        loop = asyncio.get_running_loop()
        if self._swept_at is not None and loop.time() - self._swept_at < ORPHAN_SWEEP_SECONDS:
            return 0
        self._swept_at = loop.time()
        threads, _total = self.store.list_threads(include_archived=True, limit=100_000)
        referenced = {t["sandbox_id"] for t in threads if t.get("sandbox_id")}
        killed = 0
        for provider in enumerable():
            lister = getattr(provider, "list_unreferenced", None)
            if lister is None:
                continue
            try:
                orphans = await lister(referenced, min_age=ORPHAN_GRACE_SECONDS)
            except Exception as exc:
                logger.warning("orphan sweep: listing %s sandboxes failed: %r",
                               getattr(provider, "kind", "?"), exc)
                continue
            if not orphans:
                continue
            try:
                killed += await provider.kill_all(orphans)
            except Exception as exc:
                logger.warning("orphan sweep: terminating on %s failed: %r",
                               getattr(provider, "kind", "?"), exc)
                continue
            logger.info("orphan sweep: terminated %d unreferenced %s sandbox(es): %s",
                        len(orphans), getattr(provider, "kind", "?"), ", ".join(orphans))
        return killed

    async def _rotate_tokens(self, threads: list[dict]) -> int:
        """Refresh the shared GitHub user token and update running threads' secrets.

        All threads share one user token (§4.2), so refresh once and then
        ``Secret.update`` every running thread's two secrets. The E2B proxy
        picks the new value up on the next request (verified in P0).
        """
        creds = getattr(self.runner, "credentials", None)
        channel = getattr(self.runner, "channel", None)
        expires_soon = getattr(creds, "expires_soon", None)
        refresh = getattr(creds, "refresh", None)
        if not expires_soon or not refresh or channel is None:
            return 0
        running = [t for t in threads
                   if t.get("sandbox_state") == "running" and t.get("github_secret")]
        if not running or not expires_soon():
            return 0
        token = await refresh()
        updated = 0
        for t in running:
            try:
                await channel.update(t["github_secret"], token.value)
                updated += 1
            except Exception:
                logger.warning("secret rotation failed for %s", t["id"], exc_info=True)
        if updated:
            logger.info("rotated github token for %d running sandbox(es)", updated)
        return updated