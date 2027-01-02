"""SQLite persistence for threads, events and session backups."""

import contextlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path

#: What a sandbox provider row stored before Tenki Sandbox became Luxor AI.
#: The kind and this endpoint are rewritten in place on open (see
#: ``Store._migrate_luxor_kind``).
_LEGACY_LUXOR_KIND = "tenki"
_LEGACY_LUXOR_BASE_URL = "https://api.tenki.cloud"
#: The catalogue's endpoint default (sandbox/catalog.py: LUXOR), duplicated
#: here because the store does not import the provider catalogue.
_LUXOR_BASE_URL = "https://api.luxor.ai"

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id            TEXT PRIMARY KEY,          -- "p-" + 12 hex
    name          TEXT NOT NULL UNIQUE,      -- e.g. "ankacloud"
    repo_url      TEXT NOT NULL,             -- https://github.com/<owner>/<repo>
    default_branch TEXT NOT NULL DEFAULT 'main',
    template      TEXT,                      -- overrides E2B_TEMPLATE, empty = global default
    vcpu          INTEGER,
    ram_mb        INTEGER,
    env_json      TEXT NOT NULL DEFAULT '{}',
    github_write  INTEGER NOT NULL DEFAULT 1,
    default_provider_id TEXT REFERENCES providers(id),  -- empty = global default provider
    color         TEXT,                      -- sidebar identity, e.g. "#3f6f8a"; NULL = default
    created_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS providers (
    id             TEXT PRIMARY KEY,         -- "pv-" + 12 hex
    name           TEXT NOT NULL UNIQUE,
    api_type       TEXT NOT NULL DEFAULT 'openai',
    base_url       TEXT NOT NULL DEFAULT '',
    api_key        TEXT NOT NULL DEFAULT '', -- plaintext, same trust boundary as project env
    is_default     INTEGER NOT NULL DEFAULT 0, -- at most one row: the global default
    created_at     REAL NOT NULL
);
-- The models a provider serves. One provider config (api type, base URL, key),
-- several enabled models; exactly one is the provider's default. Thread-level
-- selection points here (threads.llm_model_id), so a custom model name always
-- travels with its explicit context_window / output_limit instead of ankaloop's
-- name heuristics.
CREATE TABLE IF NOT EXISTS provider_models (
    id             TEXT PRIMARY KEY,         -- "pvm-" + 12 hex
    provider_id    TEXT NOT NULL REFERENCES providers(id),
    model          TEXT NOT NULL,
    context_window INTEGER,                  -- NULL = sandbox config default
    output_limit   INTEGER,
    reasoning_effort TEXT,                   -- NULL = ANKA_REASONING_EFFORT / ankaloop default
    supports_images INTEGER,                 -- NULL = models.dev/default; 1 = vision; 0 = text-only
    is_default     INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    UNIQUE(provider_id, model)
);
CREATE TABLE IF NOT EXISTS sandbox_providers (
    id             TEXT PRIMARY KEY,         -- "sp-" + 12 hex
    name           TEXT NOT NULL UNIQUE,
    kind           TEXT NOT NULL,            -- catalog kind: "e2b" | "luxor" | "runta" | "gmi" | "instabox" | "tensorlake" | "daytona" | "sandcovery" | "docker"
    settings_json  TEXT NOT NULL DEFAULT '{}', -- provider-specific settings (see sandbox/catalog.py)
    is_default     INTEGER NOT NULL DEFAULT 0, -- at most one row: the global default
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_servers (
    id             TEXT PRIMARY KEY,         -- "ms-" + 12 hex
    name           TEXT NOT NULL UNIQUE,     -- also the model-facing tool prefix (mcp__<name>__<tool>)
    transport      TEXT NOT NULL DEFAULT 'stdio', -- "stdio" | "http"
    command        TEXT,                     -- stdio: what to run in the sandbox
    args_json      TEXT NOT NULL DEFAULT '[]',
    env_json       TEXT NOT NULL DEFAULT '{}',
    url            TEXT,                     -- http: Streamable HTTP endpoint
    headers_json   TEXT NOT NULL DEFAULT '{}',
    enabled        INTEGER NOT NULL DEFAULT 1,
    home_agent     INTEGER NOT NULL DEFAULT 0, -- remote servers the home agent may call too
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key            TEXT PRIMARY KEY,
    value          TEXT NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    origin TEXT NOT NULL,
    template TEXT,
    repo_url TEXT,
    project_id TEXT REFERENCES projects(id),
    branch TEXT,
    github_secret TEXT,
    sandbox_id TEXT,
    sandbox_provider_id TEXT,                -- which provider created the sandbox
    agent_url TEXT,                          -- set when the provider assigns one per exposure
    sandbox_state TEXT NOT NULL DEFAULT 'none',
    agent_state TEXT NOT NULL DEFAULT 'idle',
    sandbox_api_key TEXT,
    current_turn_id TEXT,
    session_backup TEXT,
    skills_json TEXT NOT NULL DEFAULT '[]',  -- names of skills bound to this thread
    titles_generated INTEGER NOT NULL DEFAULT 0, -- 1 = the title is ours, not the user's
    title_seeded INTEGER NOT NULL DEFAULT 0, -- 1 = the name is the user's words (provisional)
    notify_on_complete INTEGER NOT NULL DEFAULT 0, -- push a Telegram notice when a turn ends
    llm_model_id TEXT,                       -- per-thread provider_models row; NULL = resolved default
    llm_effort TEXT,                         -- per-thread reasoning effort; NULL = provider/env default
    created_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    archived_at REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    turn_id TEXT,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS events_thread_seq ON events(thread_id, seq);
CREATE INDEX IF NOT EXISTS events_thread_id ON events(thread_id, id);
CREATE TABLE IF NOT EXISTS telegram_bindings (
    chat_id TEXT NOT NULL,
    topic_id TEXT,
    current_thread_id TEXT,
    PRIMARY KEY (chat_id, topic_id)
);
CREATE TABLE IF NOT EXISTS attachments (
    id         TEXT PRIMARY KEY,           -- "att-" + 12 hex
    thread_id  TEXT NOT NULL,              -- a thread id or "home"
    name       TEXT NOT NULL,              -- sanitized original file name
    mime       TEXT NOT NULL,              -- sniffed image/*
    size       INTEGER NOT NULL,
    data       BLOB NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS attachments_thread ON attachments(thread_id, created_at);
CREATE VIEW IF NOT EXISTS messages AS
    SELECT thread_id, turn_id, type AS role, payload_json, created_at
    FROM events
    WHERE type IN ('user.message', 'assistant.message');
"""


def now() -> float:
    return time.time()


class Store:
    """Thread-safe synchronous SQLite store; async callers wrap with to_thread."""

    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            # WAL + NORMAL fsync: streaming turns append thousands of events
            # (one commit per chunk); delete-mode/FULL made each one an fsync
            # and blocked readers. journal_mode persists in the file after the
            # first writer sets it, but re-assert both on every open so a fresh
            # process against a new or copy-restored DB is always correct.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add columns that pre-existing databases are missing (§2.1).

        Foreign keys are not enforced (no PRAGMA foreign_keys), so the
        REFERENCES clauses document intent only; ``delete_provider`` /
        ``delete_project`` do the actual in-use checks.
        """
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(threads)")}
        for name, decl in (
            ("project_id", "TEXT REFERENCES projects(id)"),
            ("branch", "TEXT"),
            ("github_secret", "TEXT"),
            ("skills_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("mcp_json", "TEXT NOT NULL DEFAULT '[]'"),
            # 1 = the current title was generated by the control plane (or
            # replaced the placeholder); 0 = the user set it and owns it.
            ("titles_generated", "INTEGER NOT NULL DEFAULT 0"),
            # 1 = the title is the opening line of the message that names the
            # thread, set as the message arrives so a completion push never
            # reads "New thread". Not final: the model may still replace it.
            ("title_seeded", "INTEGER NOT NULL DEFAULT 0"),
            ("notify_on_complete", "INTEGER NOT NULL DEFAULT 0"),
            # Per-thread LLM selection (NULL = the resolved provider; see
            # AgentRunner.thread_llm_provider).
            ("llm_model_id", "TEXT"),
            ("llm_effort", "TEXT"),
        ):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE threads ADD COLUMN {name} {decl}")
        # Dev iterations of this feature stored a per-thread model string, then
        # a provider id; the shipped design selects a provider_models row.
        for stale in ("llm_model", "llm_provider_id"):
            if stale in cols:
                with contextlib.suppress(sqlite3.OperationalError):
                    self._conn.execute(f"ALTER TABLE threads DROP COLUMN {stale}")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(mcp_servers)")}
        if "home_agent" not in cols:
            self._conn.execute("ALTER TABLE mcp_servers ADD COLUMN home_agent INTEGER NOT NULL DEFAULT 0")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(projects)")}
        if "default_provider_id" not in cols:
            self._conn.execute(
                "ALTER TABLE projects ADD COLUMN default_provider_id TEXT REFERENCES providers(id)"
            )
        self._migrate_provider_models()
        model_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(provider_models)")}
        if model_cols and "supports_images" not in model_cols:
            self._conn.execute("ALTER TABLE provider_models ADD COLUMN supports_images INTEGER")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(threads)")}
        for name in ("sandbox_provider_id", "agent_url"):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE threads ADD COLUMN {name} TEXT")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(projects)")}
        if "sandbox_provider_id" not in cols:
            self._conn.execute("ALTER TABLE projects ADD COLUMN sandbox_provider_id TEXT")
        if "color" not in cols:
            self._conn.execute("ALTER TABLE projects ADD COLUMN color TEXT")
        self._migrate_luxor_kind()

    def _migrate_luxor_kind(self) -> None:
        """Move sandbox provider rows from the Tenki rebrand to Luxor.

        Tenki Sandbox is now Luxor AI: the catalogue kind is ``luxor``, and a
        verified row's endpoint default moved from ``api.tenki.cloud`` to
        ``api.luxor.ai``. Rows written before that rename would otherwise
        resolve to a kind that no longer exists (a thread's sandbox could no
        longer be rebuilt), so they are rewritten in place. Only the default
        endpoint is touched; a stored non-empty value is kept exactly as it
        is, since a deployment may pin an endpoint deliberately.
        """
        self._conn.execute(
            "UPDATE sandbox_providers SET kind = 'luxor' WHERE kind = ?",
            (_LEGACY_LUXOR_KIND,),
        )
        self._migrate_pinned_luxor_endpoint()

    def _migrate_pinned_luxor_endpoint(self) -> None:
        """Point verified Luxor rows at the current API host.

        ``_clean_settings`` pins a verified kind's ``endpoint`` setting to the
        catalogue default, so a row that still stores the old host would be
        rewritten on its next save anyway; doing it here means the endpoint a
        sandbox actually dials follows the rebrand without waiting for an
        edit.
        """
        for row in self._conn.execute(
            "SELECT id, settings_json FROM sandbox_providers WHERE kind = 'luxor'"
        ).fetchall():
            try:
                settings = json.loads(row["settings_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if settings.get("base_url") != _LEGACY_LUXOR_BASE_URL:
                continue
            settings["base_url"] = _LUXOR_BASE_URL
            self._conn.execute(
                "UPDATE sandbox_providers SET settings_json = ? WHERE id = ?",
                (json.dumps(settings), row["id"]),
            )

    def _migrate_provider_models(self) -> None:
        """Move the provider's model settings into provider_models rows.

        Provider rows built before this table carried one model's settings
        inline (``model`` / ``context_window`` / ``output_limit`` /
        ``reasoning_effort`` columns); that one model becomes the provider's
        default ``provider_models`` row and the columns are dropped.
        """
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(providers)")}
        if "model" not in cols:
            return  # built on the current schema
        for row in self._conn.execute(
            "SELECT id, model, context_window, output_limit, reasoning_effort FROM providers"
        ).fetchall():
            if row["model"]:
                self._conn.execute(
                    "INSERT OR IGNORE INTO provider_models(id, provider_id, model,"
                    " context_window, output_limit, reasoning_effort, is_default, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    ("pvm-" + uuid.uuid4().hex[:12], row["id"], row["model"],
                     row["context_window"], row["output_limit"], row["reasoning_effort"], now()),
                )
        for column in ("model", "context_window", "output_limit", "reasoning_effort"):
            with contextlib.suppress(sqlite3.OperationalError):
                self._conn.execute(f"ALTER TABLE providers DROP COLUMN {column}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- threads ---------------------------------------------------------

    def create_thread(self, *, title: str, origin: str, template: str | None = None,
                      repo_url: str | None = None, project_id: str | None = None,
                      branch: str | None = None, skills: list[str] | None = None,
                      mcp_servers: list[str] | None = None,
                      sandbox_provider_id: str | None = None,
                      titles_generated: int = 0,
                      title_seeded: int = 0,
                      notify_on_complete: bool = False,
                      llm_model_id: str | None = None,
                      llm_effort: str | None = None,
                      thread_id: str) -> dict:
        ts = now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO threads(id, title, origin, template, repo_url, project_id, branch,"
                " skills_json, mcp_json, sandbox_provider_id, titles_generated,"
                " title_seeded, notify_on_complete, llm_model_id, llm_effort, created_at,"
                " last_active_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, title, origin, template, repo_url, project_id, branch,
                 json.dumps(list(skills or [])), json.dumps(list(mcp_servers or [])),
                 sandbox_provider_id, titles_generated, title_seeded,
                 int(bool(notify_on_complete)), llm_model_id, llm_effort, ts, ts),
            )
            self._conn.commit()
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def list_live_threads(self) -> list[dict]:
        """Every unarchived thread, for views that need the whole set (board).

        The row is the list shape plus the last real turn event and the
        thread's last request, which is all the board needs to place it. A
        thread's own ``last_active_at`` only moves when a turn completes, so a
        request that is still running would look older than it is.
        """
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {self._THREAD_LIST_COLUMNS},"
                " (SELECT e.type FROM events e WHERE e.thread_id = t.id"
                "   AND e.type IN ('user.message', 'assistant.message', 'turn.error', 'turn.cancelled')"
                "   ORDER BY e.seq DESC LIMIT 1) AS last_event_type,"
                " (SELECT e.created_at FROM events e WHERE e.thread_id = t.id"
                "   AND e.type = 'user.message' ORDER BY e.seq DESC LIMIT 1) AS last_message_at"
                " FROM threads t LEFT JOIN projects p ON p.id = t.project_id"
                " WHERE t.archived_at IS NULL"
                " ORDER BY t.last_active_at DESC"
            ).fetchall()
        return [self._thread_row(r) for r in rows]

    def get_thread(self, thread_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT t.*, p.name AS project_name FROM threads t"
                " LEFT JOIN projects p ON p.id = t.project_id WHERE t.id = ?",
                (thread_id,),
            ).fetchone()
        return self._thread_row(row)

    # Columns for list views: everything except session_backup, which is the
    # full agent session snapshot (hundreds of KB per thread) and is only
    # needed by get_thread() for sandbox restore. Secret reference columns
    # stay here for internal callers (reconciler token rotation); the web
    # layer strips them from API responses.
    _THREAD_LIST_COLUMNS = (
        "t.id, t.title, t.origin, t.template, t.repo_url, t.project_id, t.branch,"
        " t.github_secret, t.sandbox_id, t.sandbox_provider_id, t.agent_url,"
        " t.sandbox_state, t.agent_state,"
        " t.sandbox_api_key, t.current_turn_id, t.skills_json, t.mcp_json,"
        " t.created_at, t.titles_generated, t.notify_on_complete,"
        " t.llm_model_id, t.llm_effort,"
        " t.last_active_at, t.archived_at, p.name AS project_name"
    )

    def list_threads(self, *, include_archived: bool = False, limit: int = 100,
                     offset: int = 0) -> tuple[list[dict], int]:
        where = "" if include_archived else " WHERE t.archived_at IS NULL"
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM threads t{where}"
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT {self._THREAD_LIST_COLUMNS} FROM threads t"
                f" LEFT JOIN projects p ON p.id = t.project_id{where}"
                " ORDER BY t.last_active_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [self._thread_row(r) for r in rows], total

    @staticmethod
    def _thread_row(row: sqlite3.Row | None) -> dict | None:
        """Row -> dict, with the thread's JSON columns decoded."""
        if row is None:
            return None
        d = dict(row)
        d["skills"] = json.loads(d.pop("skills_json", None) or "[]")
        d["mcp_servers"] = json.loads(d.pop("mcp_json", None) or "[]")
        return d

    def update_thread(self, thread_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        params = [*fields.values(), thread_id]
        with self._lock:
            self._conn.execute(f"UPDATE threads SET {cols} WHERE id = ?", params)
            self._conn.commit()

    # -- events ----------------------------------------------------------

    def max_event_seq(self, thread_id: str) -> int:
        """Highest seq persisted for a thread (0 when it has no events)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE thread_id = ?", (thread_id,)
            ).fetchone()
        return int(row["max_seq"])

    def append_event(self, *, thread_id: str, turn_id: str | None, type: str, payload: dict,
                     seq: int | None = None) -> dict:
        """Persist one event. ``seq`` is reserved by the caller when the thread
        also carries unpersisted events (live chunks), so the two cannot share
        a number; it is still forced above everything already stored."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE thread_id = ?", (thread_id,)
            ).fetchone()
            seq = max(seq or 0, row["max_seq"] + 1)
            self._conn.execute(
                "INSERT INTO events(thread_id, turn_id, seq, type, payload_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (thread_id, turn_id, seq, type, json.dumps(payload, ensure_ascii=False), now()),
            )
            self._conn.commit()
        return {"thread_id": thread_id, "turn_id": turn_id, "seq": seq, "type": type, "payload": payload}

    def append_events(self, rows: Iterable[dict]) -> list[dict]:
        """Persist a batch of pre-sequenced events in one transaction.

        The caller (``EventBus``) owns ``seq``, because it also numbers events
        that are never stored. A coalesced row carries the first seq of the span
        it stands for, so a batch is written in seq order to keep a thread's
        history ordered; reusing a number is caught by the ``events_thread_seq``
        index rather than by a check here.
        """
        rows = sorted(rows, key=lambda row: row["seq"])
        if not rows:
            return []
        written_at = now()
        with self._lock:
            try:
                for row in rows:
                    self._conn.execute(
                        "INSERT INTO events(thread_id, turn_id, seq, type, payload_json, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (row["thread_id"], row["turn_id"], row["seq"], row["type"],
                         json.dumps(row["payload"], ensure_ascii=False),
                         row.get("created_at") or written_at),
                    )
            except BaseException:
                self._conn.rollback()
                raise
            self._conn.commit()
        return rows

    def get_events(self, thread_id: str, *, after_seq: int = 0, limit: int = 1000,
                   types: Iterable[str] | None = None) -> list[dict]:
        """Events after ``after_seq``, optionally only those ``types``.

        Streamed ``chunk`` fragments are never stored (they are live-only, see
        ``EventBus``), so the table holds only events worth replaying; ``types``
        still lets a caller narrow a page further.
        """
        sql = "SELECT * FROM events WHERE thread_id = ? AND seq > ?"
        params: list = [thread_id, after_seq]
        types = list(types) if types is not None else None
        if types is not None:
            sql += f" AND type IN ({', '.join('?' * len(types))})"
            params.extend(types)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY seq LIMIT ?", (*params, limit)).fetchall()
        return [
            {
                "seq": r["seq"],
                "turn_id": r["turn_id"],
                "type": r["type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def latest_event(self, thread_id: str, type: str | None = None) -> dict | None:
        """Most recent event of a thread (optionally of one type), if any."""
        sql = "SELECT * FROM events WHERE thread_id = ?"
        params: list = [thread_id]
        if type is not None:
            sql += " AND type = ?"
            params.append(type)
        with self._lock:
            row = self._conn.execute(sql + " ORDER BY seq DESC LIMIT 1", params).fetchone()
        if row is None:
            return None
        return {
            "seq": row["seq"],
            "turn_id": row["turn_id"],
            "type": row["type"],
            "payload": json.loads(row["payload_json"]),
            "created_at": row["created_at"],
        }

    def turn_terminal_type(self, thread_id: str, turn_id: str) -> str | None:
        """Latest terminal event already published for a turn, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT type FROM events WHERE thread_id = ? AND turn_id = ?"
                " AND type IN ('turn.complete', 'turn.error', 'turn.cancelled')"
                " ORDER BY seq DESC LIMIT 1",
                (thread_id, turn_id),
            ).fetchone()
        return row["type"] if row else None

    def turn_started_at(self, thread_id: str, turn_id: str) -> float | None:
        """When the turn started (from its turn.start event), if recorded."""
        with self._lock:
            row = self._conn.execute(
                "SELECT created_at FROM events WHERE thread_id = ? AND turn_id = ?"
                " AND type = 'turn.start' ORDER BY seq DESC LIMIT 1",
                (thread_id, turn_id),
            ).fetchone()
        return row["created_at"] if row else None

    def get_message(self, thread_id: str, turn_id: str, role: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM messages WHERE thread_id = ? AND turn_id = ? AND role = ?",
                (thread_id, turn_id, role),
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    # -- attachments ---------------------------------------------------------

    def create_attachment(self, *, thread_id: str, name: str, mime: str,
                          data: bytes) -> dict:
        """Store one image attachment and return its public metadata."""
        attachment_id = "att-" + uuid.uuid4().hex[:12]
        ts = now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO attachments(id, thread_id, name, mime, size, data, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (attachment_id, thread_id, name, mime, len(data),
                 sqlite3.Binary(data), ts),
            )
            self._conn.commit()
        return {"id": attachment_id, "thread_id": thread_id, "name": name,
                "mime": mime, "size": len(data), "created_at": ts}

    def get_attachment(self, attachment_id: str) -> dict | None:
        """One attachment including its bytes (``data``), or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM attachments WHERE id = ?", (attachment_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"], "thread_id": row["thread_id"], "name": row["name"],
            "mime": row["mime"], "size": row["size"], "data": bytes(row["data"]),
            "created_at": row["created_at"],
        }

    def list_attachments(self, thread_id: str) -> list[dict]:
        """A thread's attachments, metadata only (newest last)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, thread_id, name, mime, size, created_at FROM attachments"
                " WHERE thread_id = ? ORDER BY created_at, id",
                (thread_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- Telegram bindings (§3.6) ------------------------------------------

    @staticmethod
    def _topic(topic_id: int | str | None) -> str | None:
        # NULL (not "") for "no topic": a private chat must have exactly one row.
        return None if topic_id in (None, "") else str(topic_id)

    def get_telegram_binding(self, chat_id: int | str, topic_id: int | str | None = None) -> dict | None:
        """The chat's (or forum topic's) binding: current_thread_id may be NULL."""
        topic = self._topic(topic_id)
        where = "chat_id = ? AND topic_id IS NULL" if topic is None else "chat_id = ? AND topic_id = ?"
        with self._lock:
            row = self._conn.execute(
                f"SELECT chat_id, topic_id, current_thread_id FROM telegram_bindings WHERE {where}",
                (str(chat_id),) if topic is None else (str(chat_id), topic),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_telegram_binding(self, chat_id: int | str, topic_id: int | str | None,
                             thread_id: str | None) -> None:
        """Point a chat at a thread (NULL = home agent); creates the row on first use.

        Update, then insert when no row matched: SQLite treats NULLs as
        distinct in the (chat_id, topic_id) primary key, so an upsert would
        add a second "no topic" row for the same chat instead of updating it.
        """
        chat, topic = str(chat_id), self._topic(topic_id)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE telegram_bindings SET current_thread_id = ?"
                " WHERE chat_id = ? AND (topic_id = ? OR (topic_id IS NULL AND ? IS NULL))",
                (thread_id, chat, topic, topic),
            )
            if cur.rowcount == 0:
                self._conn.execute(
                    "INSERT INTO telegram_bindings(chat_id, topic_id, current_thread_id) VALUES (?, ?, ?)",
                    (chat, topic, thread_id),
                )
            self._conn.commit()

    def list_telegram_bindings(self) -> list[tuple[int, int | None]]:
        """Every chat (and forum topic) that has used the channel, as ``(chat_id, topic_id)``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT chat_id, topic_id FROM telegram_bindings ORDER BY chat_id"
            ).fetchall()
        return [(int(r["chat_id"]), int(r["topic_id"]) if r["topic_id"] is not None else None) for r in rows]

    def list_telegram_thread_ids(self) -> list[str]:
        """Threads some chat currently points at (for event subscriptions)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT current_thread_id FROM telegram_bindings"
                " WHERE current_thread_id IS NOT NULL"
            ).fetchall()
        return [r["current_thread_id"] for r in rows]

    # -- projects ---------------------------------------------------------

    def create_project(self, *, name: str, repo_url: str, default_branch: str = "main",
                       template: str | None = None, vcpu: int | None = None,
                       ram_mb: int | None = None, env: dict | None = None,
                       github_write: bool = True, default_provider_id: str | None = None,
                       sandbox_provider_id: str | None = None, color: str | None = None,
                       project_id: str) -> dict:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO projects(id, name, repo_url, default_branch, template, vcpu,"
                    " ram_mb, env_json, github_write, default_provider_id, sandbox_provider_id,"
                    " color, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (project_id, name, repo_url, default_branch, template, vcpu, ram_mb,
                     json.dumps(env or {}), 1 if github_write else 0, default_provider_id,
                     sandbox_provider_id, color, now()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateProjectName(name) from exc
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._project_row(row)

    def get_project_by_name(self, name: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()
        return self._project_row(row)

    def list_projects(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM projects ORDER BY created_at").fetchall()
        return [self._project_row(r) for r in rows]

    def update_project(self, project_id: str, **fields) -> dict | None:
        cols: dict = {}
        if "env" in fields:
            cols["env_json"] = json.dumps(fields.pop("env") or {})
        cols.update(fields)
        if not cols:
            return self.get_project(project_id)
        sets = ", ".join(f"{k} = ?" for k in cols)
        with self._lock:
            try:
                self._conn.execute(
                    f"UPDATE projects SET {sets} WHERE id = ?", [*cols.values(), project_id]
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateProjectName(cols.get("name", "?")) from exc
        return self.get_project(project_id)

    def delete_project(self, project_id: str) -> bool:
        """Delete a project; refuses when unarchived threads still reference it."""
        with self._lock:
            n = self._conn.execute(
                "SELECT COUNT(*) FROM threads WHERE project_id = ? AND archived_at IS NULL",
                (project_id,),
            ).fetchone()[0]
            if n:
                raise ProjectInUse(project_id, n)
            cur = self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            self._conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _project_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["env"] = json.loads(d.pop("env_json") or "{}")
        return d

    # -- providers --------------------------------------------------------

    def create_provider(self, *, name: str, api_type: str, base_url: str, api_key: str,
                        is_default: bool, provider_id: str,
                        models: list[dict]) -> dict:
        """Insert a provider and its enabled models (``models`` is validated
        service-side; exactly one row becomes the provider's default)."""
        ts = now()
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                if is_default:
                    self._conn.execute("UPDATE providers SET is_default = 0")
                self._conn.execute(
                    "INSERT INTO providers(id, name, api_type, base_url, api_key,"
                    " is_default, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (provider_id, name, api_type, base_url, api_key,
                     1 if is_default else 0, ts),
                )
                self._apply_models(provider_id, models, ts)
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise DuplicateProviderName(name) from exc
        return self.get_provider(provider_id)  # type: ignore[return-value]

    def _apply_models(self, provider_id: str, models: list[dict], ts: float) -> None:
        """Write the provider's model rows inside the caller's transaction.

        Rows with an existing ``id`` are updated in place (thread selections
        survive an edit); the rest are inserted. Exactly one row ends up the
        provider's default: the flagged one, else the first in the list.
        """
        existing = {r["id"] for r in self._conn.execute(
            "SELECT id FROM provider_models WHERE provider_id = ?", (provider_id,)
        ).fetchall()}
        default_id = None
        for m in models:
            mid = m.get("id")
            supports_images = m.get("supports_images")
            supports_images_db = None if supports_images is None else (1 if supports_images else 0)
            if mid and mid in existing:
                self._conn.execute(
                    "UPDATE provider_models SET model = ?, context_window = ?,"
                    " output_limit = ?, reasoning_effort = ?, supports_images = ?"
                    " WHERE id = ? AND provider_id = ?",
                    (m["model"], m.get("context_window"), m.get("output_limit"),
                     m.get("reasoning_effort"), supports_images_db, mid, provider_id),
                )
            else:
                mid = "pvm-" + uuid.uuid4().hex[:12]
                self._conn.execute(
                    "INSERT INTO provider_models(id, provider_id, model, context_window,"
                    " output_limit, reasoning_effort, supports_images, is_default, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (mid, provider_id, m["model"], m.get("context_window"),
                     m.get("output_limit"), m.get("reasoning_effort"), supports_images_db, ts),
                )
            if m.get("is_default") and default_id is None:
                default_id = mid
        if default_id is None:
            first = self._conn.execute(
                "SELECT id FROM provider_models WHERE provider_id = ?"
                " ORDER BY created_at, id LIMIT 1", (provider_id,),
            ).fetchone()
            default_id = first["id"]
        self._conn.execute(
            "UPDATE provider_models SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END"
            " WHERE provider_id = ?",
            (default_id, provider_id),
        )

    def get_provider(self, provider_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()
            out = self._provider_row(row)
            if out is not None:
                out["models"] = self._models_of(provider_id)
        return out

    def get_provider_model(self, model_id: str) -> tuple[dict, dict] | None:
        """The provider a model row belongs to, with its models attached — the
        pair a thread's LLM selection resolves to."""
        with self._lock:
            m = self._conn.execute(
                "SELECT * FROM provider_models WHERE id = ?", (model_id,)
            ).fetchone()
            if m is None:
                return None
            model = self._model_row(m)
            assert model is not None
            row = self._conn.execute(
                "SELECT * FROM providers WHERE id = ?", (model["provider_id"],)
            ).fetchone()
            provider = self._provider_row(row)
            if provider is None:
                return None
            provider["models"] = self._models_of(provider["id"])
        return provider, model

    def get_default_provider(self) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM providers WHERE is_default = 1").fetchone()
            out = self._provider_row(row)
            if out is not None:
                out["models"] = self._models_of(out["id"])
        return out

    def list_providers(self) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self._conn.execute(
                "SELECT * FROM providers ORDER BY created_at").fetchall()]
            models: dict[str, list[dict]] = {}
            for m in self._conn.execute(
                "SELECT * FROM provider_models ORDER BY created_at"
            ).fetchall():
                models.setdefault(m["provider_id"], []).append(self._model_row(m))
        for row in rows:
            row["models"] = models.get(row["id"], [])
        return rows

    def _models_of(self, provider_id: str) -> list[dict]:
        return [self._model_row(m) for m in self._conn.execute(
            "SELECT * FROM provider_models WHERE provider_id = ? ORDER BY created_at",
            (provider_id,),
        ).fetchall()]

    @staticmethod
    def _model_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["is_default"] = bool(d["is_default"])
        if "supports_images" in d:
            d["supports_images"] = None if d["supports_images"] is None else bool(d["supports_images"])
        return d

    def update_provider(self, provider_id: str, *, models: list[dict] | None = None,
                        **fields) -> dict | None:
        """Update columns; ``is_default=True`` makes this the only default.

        ``models`` replaces the enabled set: rows with an ``id`` are updated in
        place (thread selections survive), the rest are inserted, and rows the
        list no longer names are removed — threads pointing at a removed model
        fall back to the resolved default.
        """
        if "is_default" in fields:
            fields["is_default"] = 1 if fields["is_default"] else 0
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                if fields:
                    sets = ", ".join(f"{k} = ?" for k in fields)
                    if fields.get("is_default"):
                        self._conn.execute("UPDATE providers SET is_default = 0")
                    self._conn.execute(
                        f"UPDATE providers SET {sets} WHERE id = ?",
                        [*fields.values(), provider_id],
                    )
                if models is not None:
                    keep = [m["id"] for m in models if m.get("id")]
                    if keep:
                        placeholders = ",".join("?" * len(keep))
                        self._conn.execute(
                            f"DELETE FROM provider_models WHERE provider_id = ?"
                            f" AND id NOT IN ({placeholders})",
                            [provider_id, *keep],
                        )
                    else:
                        self._conn.execute(
                            "DELETE FROM provider_models WHERE provider_id = ?", (provider_id,)
                        )
                    self._apply_models(provider_id, models, now())
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise DuplicateProviderName(fields.get("name", "?")) from exc
        return self.get_provider(provider_id)

    def delete_provider(self, provider_id: str) -> bool:
        """Delete a provider; refuses while projects use it as their default."""
        with self._lock:
            names = [r["name"] for r in self._conn.execute(
                "SELECT name FROM projects WHERE default_provider_id = ?", (provider_id,)
            )]
            if names:
                raise ProviderInUse(provider_id, names)
            self._conn.execute("DELETE FROM provider_models WHERE provider_id = ?", (provider_id,))
            cur = self._conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
            self._conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _provider_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["is_default"] = bool(d["is_default"])
        return d

    # -- settings (key/value, same trust boundary as provider keys) ----------

    # -- sandbox providers -------------------------------------------------

    def create_sandbox_provider(self, *, name: str, kind: str, settings: dict,
                                is_default: bool = False, provider_id: str) -> dict:
        with self._lock:
            try:
                if is_default:
                    self._conn.execute("UPDATE sandbox_providers SET is_default = 0")
                self._conn.execute(
                    "INSERT INTO sandbox_providers(id, name, kind, settings_json, is_default,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (provider_id, name, kind, json.dumps(settings), 1 if is_default else 0, now()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateSandboxProviderName(name) from exc
        return self.get_sandbox_provider(provider_id)  # type: ignore[return-value]

    def get_sandbox_provider(self, provider_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandbox_providers WHERE id = ?", (provider_id,)
            ).fetchone()
        return self._sandbox_provider_row(row)

    def get_default_sandbox_provider(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandbox_providers WHERE is_default = 1 ORDER BY created_at LIMIT 1"
            ).fetchone()
        return self._sandbox_provider_row(row)

    def list_sandbox_providers(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sandbox_providers ORDER BY created_at"
            ).fetchall()
        return [self._sandbox_provider_row(r) for r in rows]

    def update_sandbox_provider(self, provider_id: str, **fields) -> dict | None:
        cols: dict = {}
        if "settings" in fields:
            cols["settings_json"] = json.dumps(fields.pop("settings") or {})
        cols.update(fields)
        if not cols:
            return self.get_sandbox_provider(provider_id)
        sets = ", ".join(f"{k} = ?" for k in cols)
        with self._lock:
            try:
                if cols.get("is_default"):
                    self._conn.execute("UPDATE sandbox_providers SET is_default = 0")
                self._conn.execute(
                    f"UPDATE sandbox_providers SET {sets} WHERE id = ?",
                    [*cols.values(), provider_id],
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateSandboxProviderName(cols.get("name", "?")) from exc
        return self.get_sandbox_provider(provider_id)

    def delete_sandbox_provider(self, provider_id: str) -> bool:
        """Delete a provider; refuses while a project or a live thread uses it."""
        with self._lock:
            projects = [r["name"] for r in self._conn.execute(
                "SELECT name FROM projects WHERE sandbox_provider_id = ?", (provider_id,)
            ).fetchall()]
            if projects:
                raise SandboxProviderInUse(provider_id, projects=projects)
            threads = [r["id"] for r in self._conn.execute(
                "SELECT id FROM threads WHERE sandbox_provider_id = ? AND sandbox_id IS NOT NULL"
                " AND archived_at IS NULL", (provider_id,)
            ).fetchall()]
            if threads:
                raise SandboxProviderInUse(provider_id, threads=threads)
            cur = self._conn.execute("DELETE FROM sandbox_providers WHERE id = ?", (provider_id,))
            self._conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _sandbox_provider_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["settings"] = json.loads(d.pop("settings_json") or "{}")
        d["is_default"] = bool(d["is_default"])
        return d

    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Upsert one setting; an empty value stores "" (not a missing row)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, value, now()),
            )
            self._conn.commit()

    def delete_setting(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            self._conn.commit()

    def ensure_setting(self, key: str, factory: Callable[[], str]) -> str:
        """Return a non-empty setting, creating and storing it once if missing."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            if row is not None and row["value"]:
                return str(row["value"])
            value = factory()
            self._conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, value, now()),
            )
            self._conn.commit()
        return value

    # -- MCP servers -------------------------------------------------------

    def create_mcp_server(self, *, name: str, transport: str, command: str | None,
                          args: list[str], env: dict[str, str], url: str | None,
                          headers: dict[str, str], enabled: bool = True,
                          home_agent: bool = False, server_id: str) -> dict:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO mcp_servers(id, name, transport, command, args_json, env_json,"
                    " url, headers_json, enabled, home_agent, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (server_id, name, transport, command, json.dumps(list(args)),
                     json.dumps(env), url, json.dumps(headers), 1 if enabled else 0,
                     1 if home_agent else 0, now()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise DuplicateMcpServerName(name) from exc
        return self.get_mcp_server(server_id)  # type: ignore[return-value]

    def get_mcp_server(self, server_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (server_id,)).fetchone()
        return self._mcp_server_row(row)

    def get_mcp_server_by_name(self, name: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM mcp_servers WHERE name = ?", (name,)).fetchone()
        return self._mcp_server_row(row)

    def list_mcp_servers(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM mcp_servers ORDER BY created_at").fetchall()
        return [self._mcp_server_row(r) for r in rows]  # type: ignore[misc]

    def update_mcp_server(self, server_id: str, **fields) -> dict | None:
        """Update columns; ``env`` / ``headers`` are replaced wholesale."""
        cols: dict = {}
        for key, column in (("args", "args_json"), ("env", "env_json"), ("headers", "headers_json")):
            if key in fields:
                cols[column] = json.dumps(fields.pop(key) or ({} if key != "args" else []))
        for flag in ("enabled", "home_agent"):
            if flag in fields:
                fields[flag] = 1 if fields[flag] else 0
        cols.update(fields)
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            with self._lock:
                try:
                    self._conn.execute(
                        f"UPDATE mcp_servers SET {sets} WHERE id = ?", [*cols.values(), server_id]
                    )
                    self._conn.commit()
                except sqlite3.IntegrityError as exc:
                    self._conn.rollback()
                    raise DuplicateMcpServerName(cols.get("name", "?")) from exc
        return self.get_mcp_server(server_id)

    def delete_mcp_server(self, server_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM mcp_servers WHERE id = ?", (server_id,))
            self._conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _mcp_server_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        for column, key, empty in (("args_json", "args", []), ("env_json", "env", {}),
                                   ("headers_json", "headers", {})):
            d[key] = json.loads(d.pop(column, None) or json.dumps(empty))
        d["enabled"] = bool(d["enabled"])
        d["home_agent"] = bool(d["home_agent"])
        return d


class DuplicateProjectName(Exception):
    pass


class DuplicateProviderName(Exception):
    pass


class DuplicateMcpServerName(Exception):
    pass


class ProviderInUse(Exception):
    def __init__(self, provider_id: str, projects: list[str]) -> None:
        super().__init__(f"provider {provider_id} is the default provider of project(s): {', '.join(projects)}")
        self.provider_id = provider_id
        self.projects = projects


class DuplicateSandboxProviderName(Exception):
    pass


class SandboxProviderInUse(Exception):
    def __init__(self, provider_id: str, *, projects: list[str] = (), threads: list[str] = ()) -> None:
        if projects:
            msg = f"sandbox provider {provider_id} is used by project(s): {', '.join(projects)}"
        else:
            msg = f"sandbox provider {provider_id} still has live sandbox(es) for thread(s): {', '.join(threads)}"
        super().__init__(msg)
        self.provider_id = provider_id
        self.projects = projects
        self.threads = threads


class ProjectInUse(Exception):
    def __init__(self, project_id: str, active_threads: int) -> None:
        super().__init__(f"project {project_id} still has {active_threads} unarchived thread(s)")
        self.project_id = project_id
        self.active_threads = active_threads