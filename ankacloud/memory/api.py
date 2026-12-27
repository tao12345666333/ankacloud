"""Memory API: the per-thread memory backend sandbox agents talk to.

Implements ankaloop's ``HttpMemoryManager`` HTTP contract (``/v1/...``,
ankaloop docs/memory.md) under a thread-scoped service root::

    /api/memory/threads/{thread_id}/v1/...

``[memory] url`` in a sandbox's config.toml is the service root
``.../api/memory/threads/{thread_id}``: ``HttpMemoryManager`` appends
``/v1/...`` to it itself, so every memory call carries the thread identity in
the URL — including the memory tool's history appends, which ankaloop tags
with ``session_id="agent"`` rather than the session id.

``scope`` (``user`` / ``project``) is a client-side distinction inside one
thread and is accepted, not keyed on: facts stay global and the notes file
belongs to the thread either way.

Scoping (issue #23, v0.5 cross-thread memory isolation):

- ``MEMORY.md`` reads/writes go to the thread's own notes file
  (``<config_dir>/memory/threads/<thread_id>/MEMORY.md``). Sandboxes never
  rewrite the global ``MEMORY.md``; only the dreamer (and the human via the
  memory UI) does, so concurrent threads no longer clobber each other's
  rewrites every turn — the conflict window shrinks to one consolidation run.
- History appends go to the global append-only event log (tagged with the
  thread id as ``session_id``), and every thread-notes write is mirrored
  there as a ``thread-memory`` event: the event log is the one channel from
  threads into global memory, consumed by the dreamer.
- The injected context is the global *consolidated* layer (MEMORY.md +
  durable facts) plus this thread's notes. Other threads' events never
  leave the control plane through this router: ``/v1/search`` returns this
  thread's notes plus the consolidated layer (MEMORY.md and facts), never
  the event log — events are raw conversation from every thread, and the
  dreamer is the only reader that needs them.
- Facts are global keys, but a thread only ever writes keys in its own
  ``<key>@<thread_id>`` namespace and only deletes keys there: the human
  layer and other threads' facts are read-only from a sandbox. Write-backs
  to global memory go through the home agent (thread returns text → home
  agent writes), as with persona.
- Persona is read-only from sandboxes.

Auth: ``Authorization: Bearer <token>`` where the token is
``Config.thread_memory_token(thread_id)`` (an HMAC of ANKACLOUD_MEMORY_TOKEN),
so a sandbox's token only opens its own thread's scope; the token is also
checked against the thread registry, so an archived (or unknown) thread's
token stops working. Without ANKACLOUD_MEMORY_TOKEN the API is disabled
(503): it is exempt from the web token, so it must never be served
unauthenticated. Sandboxes are only wired to it when the token is set.

Refused writes answer 2xx with ``{"ok": false}`` like persona does:
``HttpMemoryManager`` stages any non-2xx write in its FIFO outbox and retries
it forever, which would wedge every later memory write from that sandbox.
Reads of another namespace are a plain 404.
"""

import hmac
import logging
import re
from typing import Callable

from ankaloop.memory import MemoryManager, MemorySearchResult
from fastapi import APIRouter, Depends, Header, HTTPException

from ..config import Config

logger = logging.getLogger(__name__)

THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
THREAD_MEMORY_TAG = "thread-memory"
# Cap on the thread-notes copy mirrored into the global event log (the full
# notes stay in the thread's MEMORY.md).
MIRROR_MAX_CHARS = 8000
# Server-side cap on /v1/search: the client picks the page size, the server
# decides the most one call may return.
SEARCH_MAX_RESULTS = 50
SEARCH_DEFAULT_RESULTS = 20

# ``thread_lookup(thread_id)`` returns the thread row, or None when it does
# not exist. The row's ``archived_at`` is set once the thread is archived.
ThreadLookup = Callable[[str], "dict | None"]


def create_memory_router(config: Config, memory: MemoryManager,
                         thread_lookup: ThreadLookup | None = None) -> APIRouter:
    root = APIRouter(tags=["memory"])

    @root.get("/api/memory/health")
    async def memory_health() -> dict:
        """Credential-free reachability check for the memory callback URL.

        It answers before authentication on purpose: a sandbox can probe this
        path to distinguish "the control plane is not reachable from here"
        (transport error, proxy 403, redirect) from "the memory API requires
        authentication" (401 on any thread path). It exposes no data and does
        not depend on ANKACLOUD_MEMORY_TOKEN being set.
        """
        return {"ok": True}

    router = APIRouter(prefix="/api/memory/threads/{thread_id}/v1", tags=["memory"])
    global_store = memory.user_store

    def thread_scope(thread_id: str, authorization: str | None = Header(default=None)) -> str:
        if not config.effective_memory_token:
            raise HTTPException(status_code=503, detail="memory API disabled: ANKACLOUD_MEMORY_TOKEN is not set")
        if not THREAD_ID_RE.match(thread_id):
            raise HTTPException(status_code=400, detail="invalid thread id")
        expected = f"Bearer {config.thread_memory_token(thread_id)}"
        if not hmac.compare_digest((authorization or "").encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="invalid memory token")
        # The token is a pure function of the id, so it would otherwise stay
        # valid forever — including after archival, which is when a thread's
        # scope is meant to close.
        if thread_lookup is not None:
            thread = thread_lookup(thread_id)
            if thread is None or thread.get("archived_at"):
                raise HTTPException(status_code=401, detail="thread is archived or unknown")
        return thread_id

    # Thread notes are a single MEMORY.md file, not a MemoryStore: no
    # per-thread SQLite database or cached connection is ever created.
    def notes_file(thread_id: str):
        return global_store.memory_dir / "threads" / thread_id / "MEMORY.md"

    def read_notes(thread_id: str) -> str:
        path = notes_file(thread_id)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def scope_ok(scope: str | None) -> bool:
        """Reject scopes ankaloop does not define; both valid ones are accepted
        because the thread's own notes/facts are the only destination here."""
        return scope in (None, "", "user", "project")

    def require_scope(scope: str | None) -> None:
        if not scope_ok(scope):
            raise HTTPException(status_code=400, detail=f"unknown memory scope {scope!r}")

    def fact_category(thread_id: str, category: str | None) -> str:
        """``<category>@<thread>``: facts are global (thread writes only touch
        their own), so the UI can still tell whose fact it is."""
        base = (category or "general").strip() or "general"
        return base if base.endswith(f"@{thread_id}") else f"{base}@{thread_id}"

    def fact_owner(fact: dict | None) -> str | None:
        """The thread id a fact's category is tagged with, if any."""
        category = (fact or {}).get("category") or ""
        _, sep, owner = category.rpartition("@")
        return owner if sep and owner else None

    def thread_fact_namespace(thread_id: str) -> str:
        """Suffix of every fact key a thread may write: ``<key>@<thread_id>``."""
        return f"@{thread_id}"

    def own_fact_key(thread_id: str, key: str) -> str | None:
        """The global key for ``key`` in the thread's namespace, else None.

        A client may send the key bare (the server adds the suffix) or already
        suffixed (it was read back from a fact's key). Any other suffix names
        someone else's namespace and is refused.
        """
        if key.endswith(thread_fact_namespace(thread_id)):
            return key
        if "@" in key:
            return None
        return key + thread_fact_namespace(thread_id)

    @router.get("/context/memory")
    async def memory_context(thread_id: str = Depends(thread_scope)) -> dict:
        sections = []
        if long_term := global_store.read_long_term().strip():
            sections.append(f"## Long-term Memory\n{long_term}")
        if facts := global_store.list_facts(limit=20):
            sections.append("## Durable Facts\n" + "\n".join(
                f"- [{f['category']}] {f['key']}: {f['value']}" for f in facts))
        if thread_notes := read_notes(thread_id).strip():
            sections.append(f"## Thread Memory (this thread only)\n{thread_notes}")
        if not sections:
            return {"context": ""}
        preamble = (
            "The following is persistent memory. Long-term memory is consolidated "
            "across all threads; your memory writes go to this thread's notes."
        )
        return {"context": "<memory>\n" + "\n\n".join([preamble, *sections]) + "\n</memory>"}

    @router.get("/context/persona")
    async def persona_context(thread_id: str = Depends(thread_scope)) -> dict:
        return {"context": memory.get_persona_context()}

    @router.get("/soul")
    async def read_soul(include_default: bool = False, thread_id: str = Depends(thread_scope)) -> dict:
        return {"content": memory.read_soul(include_default=include_default)}

    @router.get("/identity")
    async def read_identity(thread_id: str = Depends(thread_scope)) -> dict:
        return {"content": memory.read_identity()}

    @router.put("/soul")
    @router.put("/identity")
    async def write_persona(thread_id: str = Depends(thread_scope)) -> dict:
        # Persona is written only from the control plane. Answer 2xx anyway:
        # HttpMemoryManager stages any non-2xx write in its FIFO outbox and
        # retries it forever, which would wedge every later memory write.
        logger.warning("thread %s tried to write persona; ignored (read-only in sandboxes)", thread_id)
        return {"ok": False, "detail": "persona is read-only from sandboxes"}

    @router.get("/long-term")
    async def read_long_term(scope: str | None = None, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        return {"content": read_notes(thread_id)}

    @router.put("/long-term")
    async def write_long_term(body: dict, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(body.get("scope"))
        content = str(body.get("content", ""))
        path = notes_file(thread_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except OSError:
            logger.exception("could not write notes for thread %s", thread_id)
            return {"ok": False}
        if content.strip():
            mirrored = content
            if len(mirrored) > MIRROR_MAX_CHARS:
                mirrored = mirrored[:MIRROR_MAX_CHARS] + "\n\n[truncated; full notes in the thread's MEMORY.md]"
            global_store.append_history(
                f"Thread notes (MEMORY.md) updated:\n\n{mirrored}",
                session_id=thread_id, tags=[THREAD_MEMORY_TAG],
            )
        return {"ok": True}

    @router.post("/history")
    async def append_history(body: dict, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(body.get("scope"))
        global_store.append_history(
            str(body.get("content", "")), session_id=thread_id, tags=body.get("tags") or None,
        )
        return {"ok": True}

    @router.get("/search")
    async def search(q: str, max_results: int = SEARCH_DEFAULT_RESULTS, scope: str | None = None,
                     thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        # Only this thread's notes. ``global_store.search_memory`` would add
        # the event log (``source="events"``) — raw conversation from every
        # thread — and the consolidated MEMORY.md/facts are already available
        # through /context/memory and /facts, so neither belongs here.
        limit = min(max(max_results, 1), SEARCH_MAX_RESULTS)
        needle = q.lower()
        results = [
            MemorySearchResult(line_number=i, content=line.strip(), source="memory")
            for i, line in enumerate(read_notes(thread_id).split("\n"), 1)
            if needle and needle in line.lower()
        ][:limit]
        return {"results": [
            {"line_number": r.line_number, "content": r.content, "source": r.source} for r in results
        ]}

    @router.get("/facts")
    async def list_facts(category: str | None = None, limit: int = 100, scope: str | None = None,
                         thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        return {"facts": global_store.list_facts(category, limit)}

    @router.get("/facts/search")
    async def search_facts(q: str, max_results: int = SEARCH_DEFAULT_RESULTS, scope: str | None = None,
                           thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        return {"facts": global_store.search_facts(q, min(max(max_results, 1), SEARCH_MAX_RESULTS))}

    # {key:path}: Starlette decodes %2F before routing, so a key like
    # "project/test-cmd" must match across "/" (or the client's write would
    # 404 and wedge its outbox). /facts/search is declared above, so it wins.
    @router.get("/facts/{key:path}")
    async def get_fact(key: str, scope: str | None = None, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        own_key = own_fact_key(thread_id, key)
        fact = global_store.get_fact(own_key) if own_key is not None else None
        if fact is None and own_key != key:
            fact = global_store.get_fact(key)
        if fact is not None and fact_owner(fact) not in (None, thread_id):
            raise HTTPException(status_code=404, detail="fact not found")
        return {"fact": fact}

    @router.put("/facts/{key:path}")
    async def upsert_fact(key: str, body: dict, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(body.get("scope"))
        own_key = own_fact_key(thread_id, key)
        if own_key is None:
            logger.warning("thread %s tried to write fact %r outside its namespace; ignored", thread_id, key)
            return {"ok": False, "detail": "facts are writable only in the thread's own key namespace"}
        # ankaloop's memory tool sends the value as `content`; its own docs
        # use `value`. Accept both or every upsert stores an empty value.
        value = body.get("value", body.get("content", ""))
        global_store.upsert_fact(
            own_key, str(value), fact_category(thread_id, body.get("category")),
            str(body.get("source", "agent")), float(body.get("confidence", 1.0)),
        )
        return {"ok": True}

    @router.delete("/facts/{key:path}")
    async def delete_fact(key: str, scope: str | None = None, thread_id: str = Depends(thread_scope)) -> dict:
        require_scope(scope)
        own_key = own_fact_key(thread_id, key)
        # Deletes are scoped by what the fact is tagged with, not by the key
        # alone: a thread must never remove the human layer or a peer's fact.
        fact = global_store.get_fact(own_key) if own_key is not None else None
        if fact is None or fact_owner(fact) != thread_id:
            return {"deleted": False}
        return {"deleted": bool(global_store.delete_fact(own_key))}

    @router.get("/stats")
    async def stats(thread_id: str = Depends(thread_scope)) -> dict:
        path = notes_file(thread_id)
        return {"user": global_store.get_stats(),
                "thread": {"has_long_term": path.exists(), "long_term_size": path.stat().st_size if path.exists() else 0}}

    root.include_router(router)
    return root
