"""Web UI routes for memory / persona management (v0.5 "memory as a product").

Sandbox agents talk to /api/memory/* with the memory token (memory/api.py);
the Web UI edits the same MemoryManager through /api/mem/*, which sits under
/api (not /api/memory) so the web bearer token guards it like every other
web route. Both paths hit the same process-wide manager, so the control
plane stays the single writer.

``MEMORY.md`` is also rewritten whole-file by the dreamer and the home agent.
A human save takes the same ``MemoryDreamerLoop.write_lock`` they use, so it
cannot land in the middle of a consolidation pass or a home rewrite (which
would then replace the human edit with their stale read). Serialization only:
the last writer still wins between a read made outside the lock and its write.
"""

from __future__ import annotations

import threading

from fastapi import APIRouter, HTTPException
from ankaloop.memory import MemoryManager

# kind -> MemoryManager writer method (persona is global-only in ankaloop,
# so everything here is user scope).
DOC_WRITERS = {
    "memory": "write_long_term",
    "soul": "write_soul",
    "identity": "write_identity",
}

# A dreamer pass holds the memory write lock for a whole read-consolidate-write
# cycle (one LLM call); a UI save waits at most this long before reporting a
# conflict instead of hanging the request.
MEMORY_WRITE_LOCK_TIMEOUT = 180.0


def create_memory_ui_router(memory: MemoryManager,
                            write_lock: threading.Lock | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/mem", tags=["memory-ui"])

    @router.get("")
    async def overview() -> dict:
        return {
            "memory": memory.read_long_term(scope="user"),
            "soul": memory.read_soul(scope="user"),
            "identity": memory.read_identity(scope="user"),
            "stats": memory.get_stats(),
        }

    @router.put("/docs/{kind}")
    async def write_doc(kind: str, body: dict) -> dict:
        writer = DOC_WRITERS.get(kind)
        if writer is None:
            raise HTTPException(status_code=400, detail="kind must be memory, soul or identity")
        content = body.get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="content must be a string")
        # A human save must not land in the middle of a dreamer pass (it would
        # be replaced by the pass's stale read) or mid home-agent rewrite:
        # both take the same lock for their whole read-rewrite cycle.
        locked = kind == "memory" and write_lock is not None
        if locked and not write_lock.acquire(timeout=MEMORY_WRITE_LOCK_TIMEOUT):
            raise HTTPException(status_code=409,
                                detail="memory consolidation is in progress; retry the save")
        try:
            # write_long_term returns False on failure (persona writers return None)
            if getattr(memory, writer)(content, scope="user") is False:
                raise HTTPException(status_code=500, detail="memory write failed")
        finally:
            if locked:
                write_lock.release()
        return {"ok": True}

    def human_facts(facts: list[dict]) -> list[dict]:
        """The Facts tab manages the human's layer; agent-written facts carry a
        ``<category>@<thread_id>`` tag and are shown separately."""
        return [f for f in facts if "@" not in (f.get("category") or "")]

    @router.get("/facts")
    async def list_facts(q: str = "", category: str | None = None, limit: int = 200) -> dict:
        if q.strip():
            return {"facts": human_facts(memory.search_facts(q.strip(), max_results=min(200, max(1, limit)), scope="user"))}
        return {"facts": human_facts(memory.list_facts(category=category, limit=max(1, limit), scope="user"))}

    @router.get("/thread-facts")
    async def list_thread_facts(limit: int = 200) -> dict:
        """Facts written by sandbox agents, grouped by the thread that wrote them.

        The memory API tags those with ``<category>@<thread_id>``; they stay
        out of the human's facts list (the Facts tab manages that layer) but
        should still be visible and removable.
        """
        facts = [f for f in memory.list_facts(limit=max(1, limit), scope="user")
                 if "@" in (f.get("category") or "")]
        return {"facts": facts}

    @router.post("/facts")
    async def upsert_fact(body: dict) -> dict:
        key = (body.get("key") or "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="key is required")
        if "/" in key:
            # the DELETE route is single-segment, so such keys would be
            # undeletable; reject them at creation instead.
            raise HTTPException(status_code=400, detail="key must not contain '/'")
        try:
            confidence = float(body.get("confidence", 1.0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="confidence must be a number") from None
        memory.upsert_fact(
            key,
            body.get("value", ""),
            category=body.get("category") or "general",
            source=body.get("source") or "user",
            confidence=confidence,
            scope="user",
        )
        return {"ok": True}

    @router.delete("/facts/{key}")
    async def delete_fact(key: str) -> dict:
        return {"deleted": bool(memory.delete_fact(key, scope="user"))}

    return router