"""MCP servers: control-plane rows -> each sandbox's ankaloop config.toml.

The sandbox agent (``anka serve``) owns the MCP client; the control plane only
decides which servers a thread gets and renders them into the config.toml the
runner pushes. These tests pin that contract: masked secrets, binding rules,
and a config.toml ankaloop can actually load.
"""

import json
import tomllib

import pytest
from test_web_api import _client

from ankacloud.mcp import McpError, McpService, home_agent_servers, resolve_mcp_servers
from ankacloud.store import Store


def _service(tmp_path) -> McpService:
    return McpService(Store(str(tmp_path / "s.db")))


def test_server_crud_masks_secrets_and_merges_updates(tmp_path):
    mcp = _service(tmp_path)
    created = mcp.create({
        "name": "Linear", "transport": "http", "url": "https://mcp.linear.app/mcp",
        "headers": {"Authorization": "Bearer secret", "X-Org": "acme"},
    })
    assert (created["name"], created["transport"], created["enabled"]) == ("linear", "http", True)
    assert created["headers"] == {"Authorization": "Bearer secret", "X-Org": "acme"}

    # A masked value ({"len": n}) keeps the stored secret; plain values replace it.
    updated = mcp.update(created["id"], {"headers": {"Authorization": {"len": 13}, "X-New": "v"}})
    assert updated["headers"] == {"Authorization": "Bearer secret", "X-New": "v"}
    # Removing a header removes it: nothing keeps a dropped credential alive.
    assert mcp.update(created["id"], {"headers": {"X-New": "v"}})["headers"] == {"X-New": "v"}

    # A transport switch must produce a complete server, not a half one.
    with pytest.raises(McpError):
        mcp.update(created["id"], {"transport": "stdio"})
    switched = mcp.update(created["id"], {"transport": "stdio", "command": "npx",
                                          "args": ["-y", "server"]})
    assert (switched["url"], switched["command"], switched["args"]) == (None, "npx", ["-y", "server"])

    with pytest.raises(McpError):
        mcp.create({"name": "linear", "command": "x"})  # duplicate name
    with pytest.raises(McpError):
        mcp.create({"name": "bad name", "command": "x"})  # becomes a tool-name prefix
    with pytest.raises(McpError):
        mcp.create({"name": "nourl", "transport": "http"})
    with pytest.raises(McpError):
        mcp.create({"name": "noheaders", "transport": "http", "url": "https://x/mcp",
                    "headers": {"A": 1}})
    mcp.delete(created["id"])
    with pytest.raises(McpError):
        mcp.get(created["id"])


def test_resolution_unbound_means_every_enabled_server(tmp_path):
    mcp = _service(tmp_path)
    a = mcp.create({"name": "alpha", "command": "a"})
    mcp.create({"name": "beta", "command": "b", "enabled": False})
    assert [s["name"] for s in resolve_mcp_servers(mcp.store, {})] == ["alpha"]
    assert [s["name"] for s in resolve_mcp_servers(mcp.store, {"mcp_servers": []})] == ["alpha"]
    assert [s["name"] for s in resolve_mcp_servers(
        mcp.store, {"mcp_servers": ["beta", "alpha", "gone"]})] == ["alpha"]
    mcp.delete(a["id"])
    assert resolve_mcp_servers(mcp.store, {"mcp_servers": ["alpha"]}) == []


def test_sandbox_config_toml_carries_the_bound_servers(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        store = client.app.state.store
        store.create_mcp_server(
            name="linear", transport="http", command=None, args=[], env={},
            url="https://mcp.linear.app/mcp", headers={"Authorization": "Bearer t"},
            server_id="ms-http",
        )
        store.create_mcp_server(
            name="files", transport="stdio", command="npx", args=["-y", "srv"],
            env={"ROOT": '/tmp/a "b"'}, url=None, headers={}, server_id="ms-stdio",
        )
        thread = store.create_thread(title="t", origin="web", thread_id="t-abc",
                                     mcp_servers=["files"])
        config = client.app.state.threads.config
        data = tomllib.loads(config.render_sandbox_config_toml(
            "t-abc", None, mcp_servers=resolve_mcp_servers(store, thread)))
        assert data["chat"]["mcp_tools_enabled"] is True
        assert data["chat"]["mcp_servers"] == ["files"]
        assert data["servers"] == {"files": {"command": "npx", "args": ["-y", "srv"],
                                             "env": {"ROOT": '/tmp/a "b"'}}}

        # No server at all: MCP tools must be off, not "ankaloop's default".
        data = tomllib.loads(config.render_sandbox_config_toml("t-abc", None, mcp_servers=[]))
        assert data["chat"]["mcp_tools_enabled"] is False
        assert "servers" not in data

    finally:
        reset()


def test_home_agent_only_gets_opted_in_http_servers(tmp_path):
    mcp = _service(tmp_path)
    remote = mcp.create({"name": "remote", "transport": "http", "url": "https://x/mcp",
                         "home_agent": True})
    mcp.create({"name": "unopted", "transport": "http", "url": "https://y/mcp"})
    stdio = mcp.create({"name": "files", "command": "npx"})
    assert stdio["home_agent"] is False
    # A stdio command would run on the control plane host: never opt-in-able.
    with pytest.raises(McpError) as exc:
        mcp.create({"name": "bad", "command": "npx", "home_agent": True})
    assert exc.value.status == 400
    assert [s["name"] for s in home_agent_servers(mcp.store)] == ["remote"]

    # Switching an opted-in server to stdio cannot keep the flag silently.
    with pytest.raises(McpError):
        mcp.update(remote["id"], {"transport": "stdio", "command": "npx"})
    assert mcp.update(remote["id"], {"transport": "stdio", "command": "npx",
                                     "home_agent": False})["home_agent"] is False
    assert home_agent_servers(mcp.store) == []
    # Disabled servers are not offered either.
    mcp.update(remote["id"], {"transport": "http", "url": "https://x/mcp", "home_agent": True,
                              "enabled": False})
    assert home_agent_servers(mcp.store) == []


def test_web_api_servers_and_thread_binding(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        r = client.post("/api/mcp/servers", json={
            "name": "linear", "transport": "http", "url": "https://mcp.linear.app/mcp",
            "headers": {"Authorization": "Bearer super-secret-token"},
        })
        assert r.status_code == 200, r.text
        assert "super-secret-token" not in r.text
        server_id = r.json()["id"]
        assert r.json()["headers"] == {"Authorization": {"len": 25}}

        listed = client.get("/api/mcp/servers").json()["servers"]
        assert [s["name"] for s in listed] == ["linear"]
        assert "super-secret-token" not in client.get("/api/mcp/servers").text

        # stdio servers cannot be probed from the control plane host
        stdio = client.post("/api/mcp/servers", json={"name": "files", "command": "npx"}).json()
        probe = client.post(f"/api/mcp/servers/{stdio['id']}/probe").json()
        assert probe["ok"] is None and "command = \"npx\"" in probe["config"]

        # A thread binds by name; a typo is a 400, not a silently ignored server.
        assert client.post("/api/threads", json={"mcp_servers": ["nope"]}).status_code == 400
        tid = client.post("/api/threads", json={"mcp_servers": ["linear"]}).json()["id"]
        assert client.get(f"/api/threads/{tid}").json()["mcp_servers"] == ["linear"]
        assert client.patch(f"/api/threads/{tid}", json={"mcp_servers": []}).json()["mcp_servers"] == []
        assert client.patch(f"/api/threads/{tid}", json={"mcp_servers": ["ghost"]}).status_code == 400

        # Deleting a server leaves the binding name behind; resolution drops it.
        assert client.delete(f"/api/mcp/servers/{server_id}").status_code == 200
        client.patch(f"/api/threads/{tid}", json={"mcp_servers": ["files"]})
        client.delete(f"/api/mcp/servers/{stdio['id']}")
        store = client.app.state.store
        assert resolve_mcp_servers(store, store.get_thread(tid)) == []
    finally:
        reset()


def test_editing_a_server_never_touches_a_running_sandbox(tmp_path, monkeypatch):
    """config.toml is rendered at creation only; a resume keeps the old set.

    The sandbox that already exists keeps the servers (and the secrets in
    them) it was created with, so an edit applies to the next sandbox, not to
    one that is running or paused.
    """
    client, reset = _client(tmp_path, monkeypatch)
    try:
        store = client.app.state.store
        store.create_mcp_server(name="linear", transport="http", command=None, args=[], env={},
                                url="https://mcp.linear.app/mcp", headers={}, server_id="ms-1")
        thread = store.create_thread(title="t", origin="web", thread_id="t-abc")
        config = client.app.state.threads.config
        at_creation = config.render_sandbox_config_toml(
            "t-abc", None, mcp_servers=resolve_mcp_servers(store, thread))
        store.update_mcp_server("ms-1", enabled=False)
        # Resuming is not a render: the runner has no path that rewrites it.
        assert not hasattr(client.app.state.threads.runner, "_refresh_mcp_config")
        assert tomllib.loads(at_creation)["servers"]["linear"]["url"] == "https://mcp.linear.app/mcp"
        # A sandbox created now would not get the disabled server.
        assert resolve_mcp_servers(store, thread) == []
    finally:
        reset()


def test_home_agent_lists_servers_without_secrets(tmp_path):
    mcp = _service(tmp_path)
    mcp.create({"name": "linear", "transport": "http", "url": "https://mcp.linear.app/mcp",
                "headers": {"Authorization": "Bearer secret"}})
    from ankacloud.home.tools import ThreadTools

    class _Threads:
        store = mcp.store

    tools = ThreadTools(_Threads(), run_async=lambda coro: None, mcp=mcp)  # type: ignore[arg-type]
    listed = tools.list_mcp_servers()["servers"]
    assert listed == [{"name": "linear", "transport": "http", "enabled": True, "home_agent": False,
                       "target": "https://mcp.linear.app/mcp", "env": [], "headers": ["Authorization"]}]
    assert "secret" not in json.dumps(listed)
