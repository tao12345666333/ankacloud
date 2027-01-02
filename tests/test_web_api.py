import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import ankacloud.main as main_mod


def test_http_client_loggers_stay_at_warning(tmp_path, monkeypatch):
    """Regression: httpx logs full request URLs at INFO; Telegram URLs embed the bot token."""
    import logging

    from ankaloop.memory import reset_memory_manager

    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    for name in ("httpx", "httpx2", "httpcore", "httpcore.http11"):
        logging.getLogger(name).setLevel(logging.NOTSET)

    reset_memory_manager()
    main_mod.build_app()
    reset_memory_manager()

    for name in ("httpx", "httpx2", "httpcore"):
        assert logging.getLogger(name).level == logging.WARNING
    assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.INFO)


def test_app_lifespan_starts_and_stops(tmp_path, monkeypatch):
    """Regression: the lifespan must run cleanly at startup and shutdown.

    Every other TestClient in the suite is used bare, so none of them ever
    execute the lifespan — that is how a missing app.state.dreamer assignment
    shipped green (PR #24 review). This test actually enters the context.
    """
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DREAM_INTERVAL_MINUTES", "0")  # keep the loop a no-op

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    with TestClient(main_mod.build_app()) as client:
        assert client.get("/api/health").json()["ok"] is True
        assert client.app.state.dreamer is not None
    reset_memory_manager()


def test_app_uses_local_memory_with_sandbox_http_profile(tmp_path, monkeypatch):
    """The control plane serves local memory even under a sandbox's HTTP profile."""
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))

    import ankaloop.config as ankaloop_config
    import ankaloop.memory as ankaloop_memory

    profile = tmp_path / "xdg" / "ankaloop"
    profile.mkdir(parents=True)
    (profile / "config.toml").write_text(
        '[memory]\nbackend = "http"\nurl = "http://sandbox.invalid/api/memory/threads/test"\n'
        'token = "thread-token"\n'
    )
    monkeypatch.setattr(ankaloop_config, "CONFIG_FILE", profile / "config.toml")
    ankaloop_memory.reset_memory_manager()

    app = main_mod.build_app()
    memory = app.state.home.memory
    assert type(memory) is ankaloop_memory.MemoryManager
    assert ankaloop_memory.get_memory_manager() is memory
    assert memory.user_store.memory_dir == tmp_path / "cfg" / "memory"
    tool = app.state.home.services().tool_registry.get_tool("memory")
    assert tool.execute(action="write", content="# local memory").success
    assert tool.execute(action="read").content == "# local memory"
    ankaloop_memory.reset_memory_manager()


def test_web_api_and_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    app = main_mod.build_app()
    client = TestClient(app)
    h = {"Authorization": "Bearer secret-token"}

    # auth enforced on web api
    assert client.get("/api/threads").status_code == 401
    assert client.post("/api/settings/memory/check").status_code == 401
    # only the memory API is exempt, by path segment — not /api/memory*
    assert client.get("/api/memoryx/y").status_code == 401
    r = client.get("/api/threads", headers=h)
    assert r.status_code == 200 and r.json() == {"threads": [], "total": 0, "has_more": False}

    # create thread
    r = client.post("/api/threads", headers=h, json={"title": "demo"})
    assert r.status_code == 200
    tid = r.json()["id"]
    assert r.json()["sandbox_state"] == "none"

    # events empty
    r = client.get(f"/api/threads/{tid}/events", headers=h)
    assert r.json() == {"events": []}

    # history can ask for the rendered types only: a long thread stores one
    # event per streamed chunk, and the UI does not replay those
    store = app.state.store
    store.append_event(thread_id=tid, turn_id="turn-1", type="chunk", payload={"content": "par"})
    store.append_event(thread_id=tid, turn_id="turn-1", type="tool", payload={"tool_name": "bash"})
    store.append_event(thread_id=tid, turn_id="turn-1", type="assistant.message", payload={"content": "partial"})
    r = client.get(f"/api/threads/{tid}/events?types=tool,assistant.message", headers=h)
    assert [e["type"] for e in r.json()["events"]] == ["tool", "assistant.message"]

    # memory api bypasses web auth (has its own token) and is disabled
    # outright when no memory token is configured
    assert client.get("/api/memory/threads/t-1/v1/stats").status_code == 503

    reset_memory_manager()


def test_history_endpoint_pages_by_turns(tmp_path, monkeypatch):
    """History loads the newest turns and counts the rest for lazy loading."""
    client, reset = _client(tmp_path, monkeypatch)
    try:
        tid = client.post("/api/threads", json={"title": "long thread"}).json()["id"]
        store = client.app.state.store
        for i in range(45):
            for kind, content in (("user.message", f"u{i}"), ("reasoning", f"r{i}"),
                                  ("assistant.message", f"a{i}")):
                store.append_event(thread_id=tid, turn_id=f"turn-{i}", type=kind,
                                   payload={"content": content})
        params = {"turns": 40, "types": "user.message,assistant.message"}

        body = client.get(f"/api/threads/{tid}/history", params=params).json()
        events = body["events"]
        assert body["earlier_messages"] == 5
        assert events[0]["type"] == "user.message" and events[0]["payload"]["content"] == "u5"
        assert [e["payload"]["content"] for e in events] == [
            x for i in range(5, 45) for x in (f"u{i}", f"a{i}")
        ]

        # Before the window starts is the previous batch; nothing remains then.
        body = client.get(f"/api/threads/{tid}/history",
                          params={**params, "before_seq": events[0]["seq"]}).json()
        older = body["events"]
        assert body["earlier_messages"] == 0
        assert [e["payload"]["content"] for e in older] == [
            x for i in range(0, 5) for x in (f"u{i}", f"a{i}")
        ]

        # after_seq is an exclusive floor (the home reset boundary): turns at
        # or before it are not counted or returned.
        end_of_fourth = next(e["seq"] for e in older if e["payload"]["content"] == "a4")
        body = client.get(f"/api/threads/{tid}/history",
                          params={**params, "after_seq": end_of_fourth}).json()
        assert body["earlier_messages"] == 0
        assert all(e["seq"] > end_of_fourth for e in body["events"])
        assert [e["payload"]["content"] for e in body["events"]] == [
            x for i in range(5, 45) for x in (f"u{i}", f"a{i}")
        ]
    finally:
        reset()


def test_live_stream_accepts_query_token(tmp_path, monkeypatch):
    """The UI's EventSource cannot send an Authorization header.

    With ANKACLOUD_WEB_TOKEN set, history loaded with the bearer header but the
    live stream 401'd; the client now passes the token as ?t=, which web_auth
    accepts on guarded paths. A missing or wrong token must still 401.
    """
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    app = main_mod.build_app()
    client = TestClient(app)
    h = {"Authorization": "Bearer secret-token"}
    tid = client.post("/api/threads", headers=h, json={"title": "stream"}).json()["id"]
    event = app.state.store.append_event(
        thread_id=tid, turn_id="turn-1", type="assistant.message", payload={"content": "hi"}
    )

    assert client.get(f"/api/threads/{tid}/stream").status_code == 401
    assert client.get(f"/api/threads/{tid}/stream?t=wrong").status_code == 401

    with client.stream("GET", f"/api/threads/{tid}/stream?t=secret-token&types=assistant.message") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = r.iter_lines()
        assert next(lines) == f"id: {event['seq']}"
        assert json.loads(next(lines).removeprefix("data: "))["type"] == "assistant.message"

    reset_memory_manager()


def test_web_api_pagination_and_rename(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    app = main_mod.build_app()
    client = TestClient(app)
    h = {"Authorization": "Bearer secret-token"}

    for i in range(3):
        client.post("/api/threads", headers=h, json={"title": f"t{i}"})

    r = client.get("/api/threads?limit=2", headers=h)
    d = r.json()
    assert len(d["threads"]) == 2 and d["total"] == 3 and d["has_more"] is True

    r = client.get("/api/threads?limit=2&offset=2", headers=h)
    d = r.json()
    assert len(d["threads"]) == 1 and d["has_more"] is False
    tid = d["threads"][0]["id"]

    # rename
    r = client.post(f"/api/threads/{tid}/rename", headers=h, json={"title": "renamed"})
    assert r.json() == {"ok": True}
    assert client.get(f"/api/threads/{tid}", headers=h).json()["title"] == "renamed"
    assert client.post(
        f"/api/threads/{tid}/rename", headers=h, json={"title": "  "}
    ).status_code == 400
    assert client.post(
        "/api/threads/t-missing/rename", headers=h, json={"title": "x"}
    ).status_code == 404

    reset_memory_manager()


def test_thread_api_strips_sensitive_fields(tmp_path, monkeypatch):
    """List/detail responses never carry the session backup blob or the
    GitHub/sandbox secret references, even when they are set in the store."""
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    app = main_mod.build_app()
    client = TestClient(app)
    h = {"Authorization": "Bearer secret-token"}

    r = client.post("/api/threads", headers=h, json={"title": "demo"})
    tid = r.json()["id"]

    from ankacloud.store import Store

    store = Store(str(tmp_path / "t.db"))
    store.update_thread(tid, session_backup="x" * 8192,
                        github_secret="ankacloud-gh-ref", sandbox_api_key="sandbox-key")
    store.close()

    for path, pick in (("/api/threads", lambda d: d["threads"]), (f"/api/threads/{tid}", lambda d: [d])):
        items = pick(client.get(path, headers=h).json())
        assert items, f"no threads returned from {path}"
        for t in items:
            for field in ("session_backup", "github_secret", "sandbox_api_key"):
                assert field not in t, f"{path} leaked {field}"

    reset_memory_manager()


def test_web_api_open_when_no_token(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here
    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    from ankacloud.main import build_app

    client = TestClient(build_app())
    assert client.get("/api/threads").status_code == 200
    assert client.get("/").status_code == 200


# -- projects API (§2.2 / §9.1 step 2) -------------------------------------

def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))  # build_app points ankaloop's CONFIG_DIR here
    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()  # drop the import-time singleton before build_app
    from ankacloud.main import build_app

    return TestClient(build_app()), reset_memory_manager


def test_projects_crud_and_masking(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        r = client.post("/api/projects", json={
            "name": "ankacloud", "repo_url": "https://github.com/example/ankacloud",
            "env": {"E2B_API_KEY": "super-secret-value", "OR_MODEL": "openai/gpt-4o"},
        })
        assert r.status_code == 200, r.text
        p = r.json()
        pid = p["id"]
        # env values are masked to lengths only; raw values never leak
        assert p["env"] == {"E2B_API_KEY": {"len": len("super-secret-value")},
                            "OR_MODEL": {"len": len("openai/gpt-4o")}}
        assert "super-secret-value" not in r.text

        r = client.get("/api/projects")
        assert [x["id"] for x in r.json()["projects"]] == [pid]

        # PUT replaces env wholesale
        r = client.put(f"/api/projects/{pid}", json={"env": {"ONLY": "xyz"}})
        assert r.json()["env"] == {"ONLY": {"len": 3}}

        # repo_url validation
        r = client.post("/api/projects", json={"name": "bad", "repo_url": "git@github.com:o/r.git"})
        assert r.status_code == 400
        r = client.post("/api/projects", json={"name": "ankacloud",
                                               "repo_url": "https://github.com/o/r.git"})
        assert r.status_code == 409  # duplicate name

        # GITHUB_TOKEN is rejected in project env: the credential chain reads it
        # from the control-plane env, and here it would leak into sandbox envs
        r = client.post("/api/projects", json={"name": "leak", "repo_url": "https://github.com/o/r",
                                               "env": {"GITHUB_TOKEN": "gh_secret"}})
        assert r.status_code == 400
        assert "control-plane" in r.json()["detail"]
        r = client.put(f"/api/projects/{pid}", json={"env": {"GITHUB_TOKEN": "gh_secret"}})
        assert r.status_code == 400
        r = client.put(f"/api/projects/{pid}", json={"env": {"ONLY": "xyz"}})
        assert r.status_code == 200  # other keys still fine

        # thread references block deletion
        r = client.post("/api/threads", json={"title": "t", "project_id": pid})
        assert r.status_code == 200
        tid = r.json()["id"]
        assert r.json()["project_name"] == "ankacloud"
        assert client.get(f"/api/threads/{tid}").json()["project_name"] == "ankacloud"

        r = client.delete(f"/api/projects/{pid}")
        assert r.status_code == 409

        # archive the thread, then deletion succeeds
        client.post(f"/api/threads/{tid}/archive")
        assert client.delete(f"/api/projects/{pid}").json() == {"ok": True}
        assert client.get(f"/api/projects/{pid}").status_code == 404

        # unknown project on thread creation
        r = client.post("/api/threads", json={"project_id": "p-missing"})
        assert r.status_code == 404
    finally:
        reset()


def test_project_color_reaches_threads(tmp_path, monkeypatch):
    """The sidebar tints each thread with its project's color, so every thread
    shape (list, single, home) carries it — normalized, or empty."""
    client, reset = _client(tmp_path, monkeypatch)
    try:
        r = client.post("/api/projects", json={
            "name": "ankacloud", "repo_url": "https://github.com/o/r", "color": "#3F6F8A",
        })
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        assert r.json()["color"] == "#3f6f8a"
        assert client.post("/api/projects", json={
            "name": "plain", "repo_url": "https://github.com/o/r2",
        }).json()["color"] is None
        r = client.put(f"/api/projects/{pid}", json={"color": "blue"})
        assert r.status_code == 400

        tid = client.post("/api/threads", json={"title": "t", "project_id": pid}).json()["id"]
        bare = client.post("/api/threads", json={"title": "u"}).json()["id"]
        listed = {t["id"]: t for t in client.get("/api/threads").json()["threads"]}
        assert listed[tid]["project_color"] == "#3f6f8a"
        assert listed[bare]["project_color"] == ""
        assert client.get(f"/api/threads/{tid}").json()["project_color"] == "#3f6f8a"
        # the home session has no project and says so
        assert client.get("/api/threads/home").json()["project_color"] == ""

        client.put(f"/api/projects/{pid}", json={"color": None})
        assert client.get(f"/api/threads/{tid}").json()["project_color"] == ""
    finally:
        reset()


def test_app_shell_and_static_assets_revalidate(tmp_path, monkeypatch):
    """The HTML shell must not be cached without revalidation.

    index.html, app.js and app.css are replaced in place on upgrade, with no
    content hashing. A cached old app.js served against a new index.html
    fails in the browser ("Cannot read properties of null (reading 'style')").
    """
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DREAM_INTERVAL_MINUTES", "0")
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "")

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    client = TestClient(main_mod.build_app())
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/static/app.css").headers["cache-control"] == "no-cache"
    # API responses keep their own caching policy
    assert "no-cache" not in client.get("/api/health").headers.get("cache-control", "")
    reset_memory_manager()


def test_served_index_matches_the_client():
    """Every id the client looks up must exist in the served index.html."""
    from ankacloud.web.routes import STATIC_DIR, check_static_assets

    assert check_static_assets() == []
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    import re

    # ids built at runtime: the thinking indicator and the token bar
    runtime = {"thinking", "token-input", "token-save"}
    ids = set(re.findall(r'\$\("([a-z0-9-]+)"\)', js)) - runtime
    missing = sorted(i for i in ids if f'id="{i}"' not in html)
    assert missing == []


def test_telegram_settings_api_stores_and_masks(tmp_path, monkeypatch):
    """The panel's whole flow: read (masked), save, read back; the env is the
    fallback until something is stored."""
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "111:ENV")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    monkeypatch.delenv("DREAM_INTERVAL_MINUTES", raising=False)

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    app = main_mod.build_app()
    client = TestClient(app)

    got = client.get("/api/settings/telegram").json()
    assert got["bot_token"] == {"len": len("111:ENV")}
    assert got["bot_token_source"] == "env"
    assert got["allowed_user_ids"] == [123456789]
    assert got["status"]["running"] is False

    # Save the masked value back (unchanged) plus a new whitelist.
    r = client.put("/api/settings/telegram", json={"bot_token": got["bot_token"],
                                                   "allowed_user_ids": "42"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "111:ENV" not in r.text
    assert body["allowed_user_ids"] == [42]
    assert body["allowed_user_ids_source"] == "db"
    assert body["bot_token_source"] == "env"

    # A real token goes to the store (the channel is not running: no token to
    # poll with in tests, so reload() is a no-op).
    r = client.put("/api/settings/telegram", json={"bot_token": "222:NEW"})
    assert r.status_code == 200
    assert r.json()["bot_token_source"] == "db"
    assert r.json()["bot_token"] == {"len": len("222:NEW")}

    bad = client.put("/api/settings/telegram", json={"allowed_user_ids": "me"})
    assert bad.status_code == 400
    assert "not a number" in bad.json()["detail"]

    # Clearing falls back to the environment again.
    r = client.put("/api/settings/telegram", json={"bot_token": None})
    assert r.json()["bot_token"] == {"len": len("111:ENV")}
    assert r.json()["bot_token_source"] == "env"
    reset_memory_manager()


def test_thread_creation_accepts_model_and_effort(tmp_path, monkeypatch):
    """A thread is created with a per-thread model + effort selection (a
    provider row's enabled model); a bad effort or unknown model is a 400, and
    unset fields leave the resolved default in charge."""
    client, reset = _client(tmp_path, monkeypatch)
    try:
        p = client.post("/api/providers", json={
            "name": "gw", "api_type": "openai", "base_url": "https://gw.example/v1",
            "model": "zai/glm-5.3", "api_key": "sk-test", "is_default": True,
        }).json()
        mid = p["models"][0]["id"]
        r = client.post("/api/threads", json={"title": "t", "model_id": mid,
                                              "effort": "HIGH"})
        assert r.status_code == 200, r.text
        t = r.json()
        assert (t["llm_model_id"], t["llm_effort"]) == (mid, "high")
        assert (t["llm_provider_name"], t["llm_model"]) == ("gw", "zai/glm-5.3")
        got = client.get(f"/api/threads/{t['id']}").json()
        assert (got["llm_provider_name"], got["llm_model"]) == ("gw", "zai/glm-5.3")

        # No selection: the fields are absent from the row, not empty strings.
        plain = client.post("/api/threads", json={"title": "u"}).json()
        assert (plain["llm_model_id"], plain["llm_effort"],
                plain["llm_provider_name"], plain["llm_model"]) == (None, None, "", "")

        r = client.post("/api/threads", json={"title": "t", "effort": "extreme"})
        assert r.status_code == 400
        assert "effort" in r.json()["detail"]
        r = client.post("/api/threads", json={"title": "t", "model_id": "pvm-missing"})
        assert r.status_code == 400
        assert "unknown model" in r.json()["detail"]
    finally:
        reset()


def test_thread_file_read_uses_threads_sandbox_provider(tmp_path, monkeypatch):
    """File reads connect through the provider that owns the thread's sandbox."""
    client, reset = _client(tmp_path, monkeypatch)
    try:
        tid = client.post("/api/threads", json={"title": "files"}).json()["id"]
        assert client.get(f"/api/threads/{tid}/files/notes.txt").status_code == 409
        client.app.state.store.update_thread(tid, sandbox_id="sbx-1", sandbox_state="running")
        assert client.get(f"/api/threads/{tid}/files/%2E%2E/notes.txt").status_code == 400

        read_paths: list[str] = []

        class FakeSandbox:
            async def files_read(self, path: str) -> str:
                read_paths.append(path)
                return "hello\n"

        class FakeProvider:
            async def connect(self, sandbox_id: str, *, timeout: int):
                assert (sandbox_id, timeout) == ("sbx-1", 60)
                return FakeSandbox()

        runner = client.app.state.threads.runner
        monkeypatch.setattr(runner, "provider_for", lambda thread, project=None: FakeProvider())

        r = client.get(f"/api/threads/{tid}/files/notes/hello.txt")

        assert r.status_code == 200, r.text
        assert r.json() == {"path": "notes/hello.txt", "content": "hello\n"}
        assert read_paths == ["/home/user/notes/hello.txt"]
    finally:
        reset()


@pytest.mark.parametrize("stage,error,status,detail", [
    ("connect", TimeoutError, 502, "sandbox not reachable"),
    ("connect", FileNotFoundError, 502, "sandbox not reachable"),
    ("read", FileNotFoundError, 404, "file not found"),
    ("read", PermissionError, 502, "sandbox file read failed"),
    ("read", RuntimeError, 502, "sandbox file read failed"),
])
def test_thread_file_read_errors(tmp_path, monkeypatch, stage, error, status, detail):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        tid = client.post("/api/threads", json={"title": "files"}).json()["id"]
        client.app.state.store.update_thread(tid, sandbox_id="sbx-1", sandbox_state="running")
        provider = AsyncMock()
        failed = provider.connect if stage == "connect" else provider.connect.return_value.files_read
        failed.side_effect = error("private provider details: token=do-not-return")
        monkeypatch.setattr(client.app.state.threads.runner, "provider_for", lambda thread: provider)

        r = client.get(f"/api/threads/{tid}/files/notes.txt")
        assert r.status_code == status
        assert r.json() == {"detail": detail}
    finally:
        reset()


def test_memory_callback_check_route_passes_configured_url_and_masks_nothing(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        captured = {}

        async def fake_check(url, *, has_token):
            captured.update(url=url, has_token=has_token)
            return {"ok": True, "url": "https://mem.example",
                    "detail": "memory callback reachable (HTTP 200) and authentication enforced (HTTP 401)"}

        monkeypatch.setattr("ankacloud.web.routes.check_memory_callback", fake_check)
        r = client.put("/api/settings/memory", json={
            "token": "k" * 32, "memory_public_url": "https://mem.example"})
        assert r.status_code == 200, r.text
        r = client.post("/api/settings/memory/check")
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        assert captured == {"url": "https://mem.example", "has_token": True}
        assert "k" * 32 not in r.text

        # Unsaved form values are what gets checked, like the Telegram check.
        r = client.post("/api/settings/memory/check", json={
            "public_url": "https://public.example",
            "memory_public_url": "https://unsaved.example/",
        })
        assert r.status_code == 200, r.text
        assert captured == {"url": "https://unsaved.example", "has_token": True}

        r = client.put("/api/settings/memory", json={"token": None})
        assert r.status_code == 200, r.text
        restored = client.post("/api/settings/memory/check", json={
            "memory_public_url": "", "public_url": "https://public.example",
            "token": "new-token"})
        assert restored.status_code == 200
        assert captured == {"url": "https://public.example", "has_token": True}
    finally:
        reset()
