import json

import pytest

from ankacloud.store import DuplicateProjectName, ProjectInUse


def test_store_roundtrip(store):
    t = store.create_thread(thread_id="t-1", title="hello", origin="web")
    assert t["sandbox_state"] == "none"
    assert t["agent_state"] == "idle"
    store.update_thread("t-1", agent_state="running", sandbox_id="sbx-1")
    t = store.get_thread("t-1")
    assert t["sandbox_id"] == "sbx-1" and t["agent_state"] == "running"

    store.update_thread("t-1", archived_at=1.0)
    assert [x["id"] for x in store.list_threads()[0]] == []
    assert [x["id"] for x in store.list_threads(include_archived=True)[0]] == ["t-1"]


def test_list_threads_pagination(store):
    for i in range(5):
        store.create_thread(thread_id=f"t-{i}", title=str(i), origin="web")
        store.update_thread(f"t-{i}", last_active_at=i + 1)  # distinct, newest first
    items, total = store.list_threads(limit=2, offset=0)
    assert [x["id"] for x in items] == ["t-4", "t-3"]
    assert total == 5
    items, total = store.list_threads(limit=2, offset=4)
    assert [x["id"] for x in items] == ["t-0"]
    assert total == 5
    # archived threads stay out of both the page and the total
    store.update_thread("t-4", archived_at=1.0)
    items, total = store.list_threads(limit=2, offset=0)
    assert [x["id"] for x in items] == ["t-3", "t-2"]
    assert total == 4


def test_board_columns_follow_the_last_turn(service, store):
    """The board's column is derived from state + the thread's last turn."""
    store.create_thread(thread_id="t-new", title="never used", origin="web")
    store.create_thread(thread_id="t-work", title="working", origin="web")
    store.update_thread("t-work", agent_state="running", current_turn_id="turn-1",
                        last_active_at=2.0)
    store.create_thread(thread_id="t-answered", title="answered", origin="web")
    store.update_thread("t-answered", last_active_at=3.0)
    store.append_event(thread_id="t-answered", turn_id="turn-1", type="user.message",
                       payload={"content": "hi"})
    store.append_event(thread_id="t-answered", turn_id="turn-1", type="assistant.message",
                       payload={"content": "done"})
    store.create_thread(thread_id="t-failed", title="failed", origin="web")
    store.update_thread("t-failed", last_active_at=4.0)
    store.append_event(thread_id="t-failed", turn_id="turn-1", type="turn.error",
                       payload={"error": "boom"})
    store.create_thread(thread_id="t-old", title="old", origin="web")
    store.update_thread("t-old", last_active_at=1.0)
    store.append_event(thread_id="t-old", turn_id="turn-1", type="user.message",
                       payload={"content": "hi"})
    store.append_event(thread_id="t-old", turn_id="turn-1", type="assistant.message",
                       payload={"content": "earlier answer"})
    store.create_thread(thread_id="t-open", title="open", origin="web")
    store.update_thread("t-open", last_active_at=1.5)
    store.append_event(thread_id="t-open", turn_id="turn-1", type="user.message",
                       payload={"content": "still going"})
    store.create_thread(thread_id="t-archived", title="archived", origin="web")
    store.update_thread("t-archived", archived_at=5.0)

    board = {t["id"]: t for t in service.board()["threads"]}
    assert set(board) == {"t-new", "t-work", "t-answered", "t-failed", "t-old", "t-open"}
    assert board["t-new"]["column"] == "todo"
    assert board["t-work"]["column"] == "progress"
    assert board["t-answered"]["column"] == "waiting"
    assert board["t-failed"]["column"] == "needs_you"
    assert board["t-old"]["column"] == "waiting"
    # A request whose turn never reported back has no answer either; the
    # store cannot tell it from an answered one, so it stays out of "Todo".
    assert board["t-open"]["column"] == "done"
    # Newest activity first, and the last request time travels with the card.
    ordered = [t["id"] for t in service.board()["threads"]]
    assert ordered.index("t-failed") < ordered.index("t-answered") < ordered.index("t-old")
    assert board["t-open"]["last_message_at"] is not None

    home = {"id": "home", "title": "Home", "agent_state": "idle",
            "created_at": 1.0, "last_active_at": 2.0}
    home_item = next(t for t in service.board(home=home)["threads"] if t["kind"] == "home")
    assert home_item["column"] == "done"


def test_events_seq_and_view(store):
    store.create_thread(thread_id="t-1", title="x", origin="web")
    e1 = store.append_event(thread_id="t-1", turn_id=None, type="user.message", payload={"content": "hi"})
    e2 = store.append_event(thread_id="t-1", turn_id="turn-1", type="assistant.message", payload={"content": "yo"})
    assert (e1["seq"], e2["seq"]) == (1, 2)
    events = store.get_events("t-1")
    assert [e["type"] for e in events] == ["user.message", "assistant.message"]
    assert store.get_events("t-1", after_seq=1)[0]["seq"] == 2
    # messages view derives role + payload
    with store._lock:
        rows = store._conn.execute("SELECT role, payload_json FROM messages WHERE thread_id='t-1'").fetchall()
    assert [r["role"] for r in rows] == ["user.message", "assistant.message"]
    assert json.loads(rows[1]["payload_json"])["content"] == "yo"


# -- projects (§2.1) -------------------------------------------------------

def test_project_crud(store):
    p = store.create_project(name="ankacloud", repo_url="https://github.com/o/r",
                             env={"A": "1"}, project_id="p-1")
    assert p["env"] == {"A": "1"} and p["github_write"] == 1 and p["default_branch"] == "main"
    assert store.get_project("p-1")["name"] == "ankacloud"
    assert store.get_project_by_name("ankacloud")["id"] == "p-1"
    assert [x["id"] for x in store.list_projects()] == ["p-1"]

    with pytest.raises(DuplicateProjectName):
        store.create_project(name="ankacloud", repo_url="https://github.com/o/r", project_id="p-2")

    store.update_project("p-1", env={"B": "2"}, default_branch="develop")  # env fully replaced
    p = store.get_project("p-1")
    assert p["env"] == {"B": "2"} and p["default_branch"] == "develop"

    assert store.delete_project("p-1") is True
    assert store.get_project("p-1") is None


def test_delete_project_blocked_by_active_thread(store):
    store.create_project(name="p", repo_url="https://github.com/o/r", project_id="p-1")
    store.create_thread(thread_id="t-1", title="x", origin="web", project_id="p-1")
    with pytest.raises(ProjectInUse):
        store.delete_project("p-1")
    store.update_thread("t-1", archived_at=1.0)
    assert store.delete_project("p-1") is True


def test_threads_carry_project_name(store):
    store.create_project(name="ankacloud", repo_url="https://github.com/o/r", project_id="p-1")
    store.create_thread(thread_id="t-1", title="hello world", origin="web",
                        project_id="p-1", branch="anka/12345678-hello-world")
    t = store.get_thread("t-1")
    assert t["project_name"] == "ankacloud" and t["branch"] == "anka/12345678-hello-world"
    items, total = store.list_threads()
    assert items[0]["project_name"] == "ankacloud" and total == 1


def test_list_threads_carry_created_at(store):
    """#88 swapped created_at out of _THREAD_LIST_COLUMNS for titles_generated.

    The home agent's list_threads summary reads thread["created_at"], so every
    call failed with KeyError("created_at"), and the Web board's created_at
    went silently None.
    """
    store.create_thread(thread_id="t-1", title="x", origin="web")
    listed, _total = store.list_threads()
    # the list row matches the full get_thread row on the column it lost
    assert listed[0]["created_at"] == store.get_thread("t-1")["created_at"] > 0


def test_list_threads_excludes_session_backup(store):
    store.create_thread(thread_id="t-1", title="x", origin="web")
    store.update_thread("t-1", session_backup='{"k": "v"}', github_secret="ankacloud-gh-t-1",
                        sandbox_api_key="sk")
    listed, _total = store.list_threads()
    assert "session_backup" not in listed[0]
    # get_thread keeps the backup: it is the restore source for the sandbox.
    assert store.get_thread("t-1")["session_backup"] == '{"k": "v"}'


def test_store_uses_wal(tmp_path):
    """Streaming turns commit per chunk; WAL + NORMAL keeps that off the disk
    fsync path and stops writers from blocking list/event readers."""
    from ankacloud.store import Store

    s = Store(str(tmp_path / "w.db"))
    try:
        assert s._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s._conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        s.close()


def test_migration_from_old_schema(config, tmp_path):
    """A DB created with the pre-P1 SCHEMA upgrades in place (§9.1 step 1)."""
    import sqlite3

    OLD_SCHEMA = """
    CREATE TABLE IF NOT EXISTS threads (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        origin TEXT NOT NULL,
        template TEXT,
        repo_url TEXT,
        sandbox_id TEXT,
        sandbox_state TEXT NOT NULL DEFAULT 'none',
        agent_state TEXT NOT NULL DEFAULT 'idle',
        sandbox_api_key TEXT,
        current_turn_id TEXT,
        session_backup TEXT,
        created_at REAL NOT NULL,
        last_active_at REAL NOT NULL,
        archived_at REAL
    );
    """
    # Pre-provider projects table: no default_provider_id column.
    OLD_PROJECTS = """
    CREATE TABLE projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        repo_url TEXT NOT NULL,
        default_branch TEXT NOT NULL DEFAULT 'main',
        template TEXT,
        vcpu INTEGER,
        ram_mb INTEGER,
        env_json TEXT NOT NULL DEFAULT '{}',
        github_write INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL
    );
    """
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(OLD_SCHEMA + OLD_PROJECTS)
    conn.execute("INSERT INTO threads(id, title, origin, created_at, last_active_at)"
                 " VALUES ('t-old', 'old', 'web', 1, 1)")
    conn.execute("INSERT INTO projects(id, name, repo_url, created_at)"
                 " VALUES ('p-old', 'old', 'https://github.com/o/r', 1)")
    conn.commit()
    conn.close()

    from ankacloud.store import Store

    s = Store(str(db))
    try:
        t = s.get_thread("t-old")
        assert t["project_id"] is None and t["branch"] is None and t["github_secret"] is None
        assert s.get_project("p-old")["default_provider_id"] is None  # column added
        assert s.get_default_provider() is None  # providers table created
        assert [p["name"] for p in s.list_projects()] == ["old"]
        p = s.create_project(name="p", repo_url="https://github.com/o/r", project_id="p-1")
        s.create_thread(thread_id="t-new", title="n", origin="web", project_id="p-1")
        assert s.get_thread("t-new")["project_name"] == "p"
        assert p["name"] == "p"
    finally:
        s.close()


def test_tenki_rows_are_migrated_to_luxor(tmp_path):
    """Tenki Sandbox is now Luxor AI: the row's kind must follow the rename.

    Without this a thread whose sandbox provider was a ``tenki`` row could no
    longer rebuild its sandbox — ``kind_spec("tenki")`` raises ``UnknownKind``.
    """
    import sqlite3

    from ankacloud.store import Store

    db = tmp_path / "tenki.db"
    first = Store(str(db))
    try:
        first.create_sandbox_provider(
            name="old", kind="tenki", is_default=True, provider_id="sp-old",
            settings={"api_key": "tk_x", "base_url": "https://api.tenki.cloud"},
        )
    finally:
        first.close()

    # A row written by an older control plane is what reopening has to fix.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sandbox_providers SET kind = 'tenki' WHERE id = 'sp-old'")
    conn.execute(
        "UPDATE sandbox_providers SET settings_json = ? WHERE id = 'sp-old'",
        (json.dumps({"api_key": "tk_x", "base_url": "https://api.tenki.cloud"}),),
    )
    conn.commit()
    conn.close()

    reopened = Store(str(db))
    try:
        row = reopened.get_sandbox_provider("sp-old")
        assert row["kind"] == "luxor"
        # The old default endpoint follows the rebrand; the key is untouched.
        assert row["settings"]["base_url"] == "https://api.luxor.ai"
        assert row["settings"]["api_key"] == "tk_x"
        assert row["is_default"] is True
    finally:
        reopened.close()


def test_a_deliberately_pinned_luxor_endpoint_is_left_alone(tmp_path):
    """Only the old default host is rewritten; a custom endpoint survives."""
    import sqlite3

    from ankacloud.store import Store

    db = tmp_path / "pinned.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE sandbox_providers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            settings_json TEXT NOT NULL DEFAULT '{}',
            is_default INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
    """)
    conn.execute(
        "INSERT INTO sandbox_providers VALUES ('sp-pin', 'pinned', 'tenki', ?, 0, 1)",
        (json.dumps({"api_key": "tk_x", "base_url": "https://luxor.internal"}),),
    )
    conn.commit()
    conn.close()

    s = Store(str(db))
    try:
        row = s.get_sandbox_provider("sp-pin")
        assert row["kind"] == "luxor"
        assert row["settings"]["base_url"] == "https://luxor.internal"
    finally:
        s.close()
