"""Memory/persona management UI routes (/api/mem/*, v0.5)."""

import pytest
from ankaloop.memory_dream import DreamRunResult
from fastapi.testclient import TestClient

import ankacloud.main as main_mod


@pytest.fixture
def web_client(tmp_path, monkeypatch):
    """build_app with an isolated memory dir (ANKACLOUD_CONFIG_DIR).

    XDG_CONFIG_HOME is pinned too: if the CONFIG_DIR alignment in build_app
    ever regresses, a stale manager would fall back to ~/.config/ankaloop —
    point it at tmp_path so that failure stays contained instead of writing
    into the real config dir.
    """
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    monkeypatch.setenv("ANKACLOUD_MEMORY_TOKEN", "mem-tok")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    app = main_mod.build_app()
    client = TestClient(app)
    yield client, {"Authorization": "Bearer secret-token"}
    reset_memory_manager()


def test_memory_ui_crud_and_auth(web_client):
    client, h = web_client

    # /api/mem is a web route: guarded by the web bearer token, NOT the
    # memory token (that one only covers /api/memory/*). Both boundaries.
    assert client.get("/api/mem").status_code == 401
    assert client.get("/api/mem", headers={"Authorization": "Bearer mem-tok"}).status_code == 401

    r = client.get("/api/mem", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"memory", "soul", "identity", "stats"}
    assert body["memory"] == ""  # fresh memory dir

    # write + read back the three docs
    for kind, content in (
        ("memory", "用户喜欢 Rust"),
        ("soul", "直接、简洁"),
        ("identity", "你是 anka"),
    ):
        r = client.put(f"/api/mem/docs/{kind}", headers=h, json={"content": content})
        assert r.json() == {"ok": True}
    body = client.get("/api/mem", headers=h).json()
    assert body["memory"] == "用户喜欢 Rust"
    assert body["soul"] == "直接、简洁"
    assert body["identity"] == "你是 anka"
    assert body["stats"]["user"]["has_long_term"] is True

    # unknown doc kind
    assert client.put("/api/mem/docs/ego", headers=h, json={"content": "x"}).status_code == 400
    # non-string content must be rejected, not silently coerced to ""
    for bad in (None, 123, ["a"]):
        assert client.put("/api/mem/docs/memory", headers=h, json={"content": bad}).status_code == 400
    assert client.get("/api/mem", headers=h).json()["memory"] == "用户喜欢 Rust"

    # facts: upsert, list, rename (upsert new + delete old), delete
    r = client.post("/api/mem/facts", headers=h, json={"key": "favorite-lang", "value": "Rust"})
    assert r.json() == {"ok": True}
    r = client.post("/api/mem/facts", headers=h, json={"key": "tz", "value": "Asia/Shanghai",
                                                       "category": "prefs"})
    assert r.json() == {"ok": True}

    facts = client.get("/api/mem/facts", headers=h).json()["facts"]
    assert {(f["key"], f["value"]) for f in facts} == {("favorite-lang", "Rust"), ("tz", "Asia/Shanghai")}

    facts = client.get("/api/mem/facts", headers=h, params={"q": "shanghai"}).json()["facts"]
    assert [f["key"] for f in facts] == ["tz"]

    # empty key is rejected
    assert client.post("/api/mem/facts", headers=h, json={"key": " ", "value": "x"}).status_code == 400
    # '/' in keys would make them undeletable (single-segment DELETE route)
    assert client.post("/api/mem/facts", headers=h, json={"key": "a/b", "value": "x"}).status_code == 400
    # non-numeric confidence is a 400, not a 500
    assert client.post("/api/mem/facts", headers=h,
                       json={"key": "c", "value": "x", "confidence": "high"}).status_code == 400

    # rename: new key upserted, old key removed
    r = client.post("/api/mem/facts", headers=h, json={"key": "timezone", "value": "Asia/Shanghai"})
    assert r.json() == {"ok": True}
    r = client.delete("/api/mem/facts/tz", headers=h)
    assert r.json() == {"deleted": True}
    keys = {f["key"] for f in client.get("/api/mem/facts", headers=h).json()["facts"]}
    assert keys == {"favorite-lang", "timezone"}

    # deleting a missing fact reports not-deleted
    r = client.delete("/api/mem/facts/nope", headers=h)
    assert r.json() == {"deleted": False}


def test_memory_ui_writes_share_manager_with_memory_api(web_client, tmp_path):
    """The Web UI and the sandbox-facing memory API must hit the same files.

    Asserting the on-disk file (not just the API round-trip) pins "same
    directory", not merely "same manager instance".
    """
    client, web = web_client
    from ankacloud.config import Config

    # The memory API only serves threads on record (archived ones refused).
    tid = client.post("/api/threads", headers=web, json={"title": "memory ui"}).json()["id"]
    mem = {"Authorization": f"Bearer {Config().thread_memory_token(tid)}"}

    client.put("/api/mem/docs/memory", headers=web, json={"content": "written by web ui"})
    context = client.get(f"/api/memory/threads/{tid}/v1/context/memory", headers=mem).json()["context"]
    assert "written by web ui" in context
    assert (tmp_path / "cfg" / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "written by web ui"


def test_memory_ui_save_waits_for_dream_pass(web_client, monkeypatch):
    """A human MEMORY.md save never lands in the middle of a dreamer pass.

    The pass reads MEMORY.md, calls the LLM, then writes its whole rewrite
    back. A save that slipped in between would be silently replaced by the
    pass's stale read, so the save must wait for the pass to finish.
    """
    import threading

    import ankacloud.web.memory as web_memory

    client, h = web_client
    loop = client.app.state.dreamer
    memory = client.app.state.home.memory
    memory.write_long_term("# before", scope="user")

    in_pass, finish_pass = threading.Event(), threading.Event()

    class BlockingDreamer:
        def run_once(self):
            in_pass.set()
            finish_pass.wait(5)
            # the pass rewrites from its read taken before the human saved
            memory.write_long_term("# dreamer", scope="user")
            return DreamRunResult(ran=True, updated=True, reason="updated")

    loop._dreamer_factory = lambda forced: BlockingDreamer()
    dream = threading.Thread(target=loop.dream_once)
    dream.start()
    assert in_pass.wait(5)

    save = threading.Thread(target=lambda: client.put(
        "/api/mem/docs/memory", headers=h, json={"content": "# human"}))
    save.start()
    save.join(0.2)
    assert save.is_alive()  # blocked behind the running pass, not written mid-pass
    finish_pass.set()
    dream.join(5)
    save.join(5)
    # The human save is the last writer, so it survives instead of being
    # clobbered by the pass's stale rewrite.
    assert memory.read_long_term(scope="user") == "# human"

    # A pass that outlives the wait reports a conflict instead of hanging.
    monkeypatch.setattr(web_memory, "MEMORY_WRITE_LOCK_TIMEOUT", 0.1)
    with loop.write_lock:
        busy = client.put("/api/mem/docs/memory", headers=h, json={"content": "# late"})
    assert busy.status_code == 409 and "consolidation" in busy.json()["detail"]
    assert memory.read_long_term(scope="user") == "# human"


def test_memory_manager_follows_ankacloud_config_dir(tmp_path, monkeypatch):
    """ANKACLOUD_CONFIG_DIR must be the one true source of memory files."""
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))

    from ankaloop.memory import get_memory_manager, reset_memory_manager

    reset_memory_manager()
    main_mod.build_app()
    assert get_memory_manager().user_store.memory_dir == tmp_path / "cfg" / "memory"
    reset_memory_manager()