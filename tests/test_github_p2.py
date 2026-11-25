"""P2 (§9.2): GitHub App user-token OAuth + refresh + rotation + /portal proxy."""

import asyncio
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FakeProvider, FakeSandbox

from ankacloud.config import Config
from ankacloud.events import EventBus
from ankacloud.github import oauth as oauth_mod
from ankacloud.github.credentials import (
    CredentialsResolver,
    GitHubAuthRequired,
    Token,
    UserTokenCredentials,
)
from ankacloud.reconciler import Reconciler
from ankacloud.runner import AgentRunner
from ankacloud.store import now
from ankacloud.web.routes import create_web_router

REPO_DIR = "/home/user/workspace/repo"


def make_config(tmp_path, monkeypatch, *, public_url="https://anka.example"):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_APP_CLIENT_SECRET", "cs")
    monkeypatch.setenv("ANKACLOUD_PUBLIC_URL", public_url)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return Config()


def fake_github(*, refresh_ok=True):
    """MockTransport acting as github.com: token exchange, refresh, /user."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        url = str(request.url)
        if url.startswith(oauth_mod.GITHUB_ACCESS_TOKEN):
            body = json.loads(request.content)
            if body.get("grant_type") == "refresh_token":
                if not refresh_ok:
                    return httpx.Response(400, json={"error": "bad_refresh_token"})
                return httpx.Response(200, json={
                    "access_token": "ghu_new", "refresh_token": "ghr_new",
                    "expires_in": 28800, "refresh_token_expires_in": 15552000,
                })
            if body.get("code") == "bad-code":
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={
                "access_token": "ghu_abc", "refresh_token": "ghr_abc",
                "expires_in": 28800, "refresh_token_expires_in": 15552000,
            })
        if url == oauth_mod.GITHUB_API + "/user":
            auth = request.headers.get("authorization", "")
            if auth.endswith("ghu_abc") or auth.endswith("ghu_new"):
                return httpx.Response(200, json={
                    "login": "octocat", "id": 7, "name": "Octo Cat", "email": None,
                })
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(404)

    return httpx.MockTransport(handler), calls


def oauth_client(config, transport):
    app = FastAPI()
    app.include_router(oauth_mod.create_oauth_router(config, transport=transport))
    return TestClient(app)


# ---------------- OAuth endpoints ----------------

async def test_oauth_full_flow_writes_token_file(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, _calls = fake_github()
    client = oauth_client(config, transport)

    r = client.get("/auth/github/start", follow_redirects=False)
    assert r.status_code == 307
    assert "client_id=cid" in r.headers["location"]
    state = r.headers["location"].split("state=")[1]

    r = client.get(f"/auth/github/callback?code=good&state={state}", follow_redirects=False)
    assert r.headers["location"].endswith("#github=ok")

    path = oauth_mod.token_file_path(config)
    data = json.loads(path.read_text())
    assert data["access_token"] == "ghu_abc"
    assert data["login"] == "octocat"
    assert data["email"] == "7+octocat@users.noreply.github.com"  # private email fallback
    assert data["expires_at"] > time.time()
    assert data["refresh_token"] == "ghr_abc"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


async def test_oauth_state_is_single_use_and_validated(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, _calls = fake_github()
    client = oauth_client(config, transport)

    client.get("/auth/github/start", follow_redirects=False)
    r = client.get("/auth/github/callback?code=good&state=bogus", follow_redirects=False)
    assert r.headers["location"].endswith("#github=error")

    r = client.get("/auth/github/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1]
    client.get(f"/auth/github/callback?code=good&state={state}", follow_redirects=False)
    r = client.get(f"/auth/github/callback?code=good&state={state}", follow_redirects=False)
    assert r.headers["location"].endswith("#github=error")  # replay rejected


async def test_oauth_github_error_redirects_to_error(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, _calls = fake_github()
    client = oauth_client(config, transport)
    r = client.get("/auth/github/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1]
    r = client.get(f"/auth/github/callback?code=bad-code&state={state}", follow_redirects=False)
    assert r.headers["location"].endswith("#github=error")
    assert oauth_mod.load_token_file(config) is None


# ---------------- UserTokenCredentials ----------------

async def test_user_token_missing_file_returns_none(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    creds = UserTokenCredentials(config)
    assert await creds.token_for(None) is None
    assert not creds.authorized()
    assert creds.status() == {"mode": "user", "authorized": False}


async def test_user_token_fresh_served_without_network(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, calls = fake_github()
    oauth_mod.write_token_file(config, {
        "access_token": "ghu_abc", "refresh_token": "ghr_abc",
        "expires_at": time.time() + 3600, "refresh_expires_at": time.time() + 10**7,
        "login": "octocat", "name": "Octo Cat", "email": "7+octocat@users.noreply.github.com",
    })
    creds = UserTokenCredentials(config, transport=transport)
    token = await creds.token_for(None)
    assert token.value == "ghu_abc" and token.login == "octocat"
    assert not any("access_token" in str(c.url) for c in calls)  # no refresh hit
    assert not creds.expires_soon()


async def test_user_token_refresh_on_expiry(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, calls = fake_github()
    oauth_mod.write_token_file(config, {
        "access_token": "ghu_old", "refresh_token": "ghr_old",
        "expires_at": time.time() - 5, "refresh_expires_at": time.time() + 10**7,
        "login": "octocat",
    })
    creds = UserTokenCredentials(config, transport=transport)
    token = await creds.token_for(None)
    assert token.value == "ghu_new"
    data = oauth_mod.load_token_file(config)
    assert data["access_token"] == "ghu_new" and data["refresh_token"] == "ghr_new"
    assert data["expires_at"] > time.time() + 8 * 3600 - 60
    assert any("grant_type" in json.loads(c.content) for c in calls
               if c.content and "grant_type" in str(c.content))


async def test_user_token_concurrent_refresh_single_http_call(tmp_path, monkeypatch):
    """Regression (PR #18 review): runner and reconciler can race on refresh;
    GitHub refresh tokens are single-use, so the second caller must reuse the
    refreshed token instead of burning it again."""
    config = make_config(tmp_path, monkeypatch)
    transport, calls = fake_github()
    oauth_mod.write_token_file(config, {
        "access_token": "ghu_old", "refresh_token": "ghr_old",
        "expires_at": time.time() - 5, "refresh_expires_at": time.time() + 10**7,
        "login": "octocat",
    })
    creds = UserTokenCredentials(config, transport=transport)
    t1, t2 = await asyncio.gather(creds.refresh(), creds.refresh())
    assert t1.value == t2.value == "ghu_new"
    refresh_posts = [c for c in calls if c.content and b"grant_type" in c.content]
    assert len(refresh_posts) == 1


async def test_oauth_start_requires_web_token_when_set(tmp_path, monkeypatch):
    """Regression (PR #18 review): /auth/github/start mints OAuth states; it
    must not be open when the control plane has a web token."""
    config = make_config(tmp_path, monkeypatch)
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "sekrit")
    from ankacloud.config import Config as C

    config = C()  # re-read env with the web token set
    transport, _calls = fake_github()
    client = oauth_client(config, transport)
    assert client.get("/auth/github/start").status_code == 401
    assert client.get("/auth/github/start?t=wrong").status_code == 401
    r = client.get("/auth/github/start?t=sekrit", follow_redirects=False)
    assert r.status_code == 307 and "state=" in r.headers["location"]


async def test_user_token_refresh_failure_raises_reauth(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, _calls = fake_github(refresh_ok=False)
    oauth_mod.write_token_file(config, {
        "access_token": "ghu_old", "refresh_token": "ghr_old",
        "expires_at": time.time() - 5, "refresh_expires_at": time.time() + 10**7,
        "login": "octocat",
    })
    creds = UserTokenCredentials(config, transport=transport)
    with pytest.raises(GitHubAuthRequired):
        await creds.token_for(None)
    assert oauth_mod.load_token_file(config)["access_token"] == "ghu_old"  # unchanged


async def test_resolver_prefers_user_token_then_pat(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    user = UserTokenCredentials(config)

    class StaticPat:
        async def token_for(self, project):
            return Token(value="ghp_pat", login="octocat")

    resolver = CredentialsResolver(user, StaticPat())
    # user token not authorized -> PAT serves
    assert (await resolver.token_for(None)).value == "ghp_pat"

    oauth_mod.write_token_file(config, {
        "access_token": "ghu_abc", "refresh_token": "ghr",
        "expires_at": time.time() + 3600, "login": "octocat",
    })
    assert (await resolver.token_for(None)).value == "ghu_abc"  # user token wins
    assert resolver.status() == {"mode": "user", "authorized": True, "login": "octocat",
                                 "expires_at": oauth_mod.load_token_file(config)["expires_at"],
                                 "refresh_expires_at": None}


async def test_resolver_exposes_rotation_hooks(tmp_path, monkeypatch):
    """Regression: runner/reconciler probe the resolver, so expiry/refresh
    must be delegated to the wrapped user token (§9.2 rotation)."""
    config = make_config(tmp_path, monkeypatch)
    resolver = CredentialsResolver(UserTokenCredentials(config), None)
    assert resolver.expires_soon() is False  # no token file yet
    oauth_mod.write_token_file(config, {
        "access_token": "ghu_old", "refresh_token": "ghr_old",
        "expires_at": time.time() + 100,  # inside the 15-min margin
    })
    assert resolver.expires_soon() is True
    transport, _calls = fake_github()
    resolver = CredentialsResolver(UserTokenCredentials(config, transport=transport), None)
    token = await resolver.refresh()
    assert token.value == "ghu_new"
    assert oauth_mod.load_token_file(config)["access_token"] == "ghu_new"


# ---------------- rotation (runner + reconciler) ----------------

class RotatingCreds:
    def __init__(self, *, soon=True, error=False):
        self.soon = soon
        self.error = error
        self.refresh_calls = 0

    def expires_soon(self):
        return self.soon

    async def refresh(self):
        self.refresh_calls += 1
        if self.error:
            raise GitHubAuthRequired("refresh rejected")
        return Token(value="tok2")


class CountingChannel:
    def __init__(self):
        self.updated = []

    async def update(self, prefix, token):
        self.updated.append((prefix, token))


async def test_runner_rotates_expiring_token(config, store):
    creds, channel = RotatingCreds(), CountingChannel()
    runner = AgentRunner(config, FakeProvider(), store=store, credentials=creds, channel=channel)
    thread = {"id": "t1", "github_secret": "pfx", "sandbox_state": "paused"}
    await runner._rotate_if_needed(thread)
    assert channel.updated == [("pfx", "tok2")]
    assert creds.refresh_calls == 1


async def test_runner_rotation_skips_fresh_token(config, store):
    creds, channel = RotatingCreds(soon=False), CountingChannel()
    runner = AgentRunner(config, FakeProvider(), store=store, credentials=creds, channel=channel)
    await runner._rotate_if_needed({"id": "t1", "github_secret": "pfx"})
    assert channel.updated == [] and creds.refresh_calls == 0


async def test_runner_rotation_reauth_is_not_fatal(config, store):
    creds, channel = RotatingCreds(error=True), CountingChannel()
    bus = EventBus(store)
    runner = AgentRunner(config, FakeProvider(), store=store, events=bus,
                         credentials=creds, channel=channel)
    store.create_thread(thread_id="t1", title="t", origin="web")
    await runner._rotate_if_needed({"id": "t1", "github_secret": "pfx"})
    assert channel.updated == []
    events = store.get_events("t1")
    assert any(e["type"] == "sandbox.setup" and e["payload"]["step"] == "github"
               and not e["payload"]["ok"] for e in events)


async def test_reconciler_rotates_once_for_all_running_threads(config, store):
    class Creds(RotatingCreds):
        pass

    runner = SimpleNamespace(credentials=RotatingCreds(), channel=CountingChannel())
    r = Reconciler(config, store, SimpleNamespace(provider=None), threads=None)
    r.runner = runner
    for tid, state, secret in [("t-a", "running", "pfx-a"), ("t-b", "running", None),
                               ("t-c", "paused", "pfx-c"), ("t-d", "running", None)]:
        store.create_thread(thread_id=tid, title=tid, origin="web")
        store.update_thread(tid, sandbox_id="sbx", sandbox_state=state,
                            agent_state="idle", last_active_at=now())
        if secret:
            store.update_thread(tid, github_secret=secret)
    stats = await r.tick()
    assert stats["rotated"] == 1  # t-a only (t-b/t-d have no secret, t-c paused)
    assert runner.channel.updated == [("pfx-a", "tok2")]
    assert runner.credentials.refresh_calls == 1


# ---------------- .agents/resume ----------------

async def test_runner_runs_resume_script_after_pause_resume(config, store):
    sandbox = FakeSandbox()
    provider = FakeProvider()
    provider.sandbox = sandbox
    runner = AgentRunner(config, provider, store=store)
    async def _noop(sandbox, thread, api_key, *, restore):
        pass
    runner._ensure_session = _noop
    thread = {"id": "t1", "sandbox_id": "sbx", "sandbox_state": "paused",
              "repo_url": "https://github.com/o/r"}
    await runner.ensure_ready(thread)
    assert any(".agents/resume" in c["cmd"] and c["cwd"] == REPO_DIR
               for c in sandbox.commands)


async def test_runner_no_resume_on_fresh_or_running(config, store):
    sandbox = FakeSandbox()
    provider = FakeProvider()
    provider.sandbox = sandbox
    runner = AgentRunner(config, provider, store=store)
    async def _noop(sandbox, thread, api_key, *, restore):
        pass
    runner._ensure_session = _noop
    # running sandbox: no resume script
    await runner.ensure_ready({"id": "t1", "sandbox_id": "sbx", "sandbox_state": "running"})
    assert not any(".agents/resume" in c["cmd"] for c in sandbox.commands)
    # fresh create (sandbox_id None): no resume script either
    sandbox.commands.clear()
    await runner.ensure_ready({"id": "t1", "sandbox_state": "none"})
    assert not any(".agents/resume" in c["cmd"] for c in sandbox.commands)


# ---------------- web: /api/github/status + /portal ----------------

class FakeThreads:
    def __init__(self, thread, credentials=None, provider=None):
        self.thread = thread
        self.runner = SimpleNamespace(credentials=credentials, provider=provider,
                                      provider_for=lambda t: provider)

    def get_thread(self, thread_id):
        return self.thread if self.thread and self.thread.get("id") == thread_id else None


async def test_github_status_endpoint(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    creds = UserTokenCredentials(config)
    router = create_web_router(FakeThreads(None, credentials=creds), None)
    app = FastAPI(); app.include_router(router)
    client = TestClient(app)
    assert client.get("/api/github/status").json() == {"mode": "user", "authorized": False}

    oauth_mod.write_token_file(config, {"access_token": "ghu_abc", "login": "octocat",
                                        "expires_at": time.time() + 3600})
    body = client.get("/api/github/status").json()
    assert body["mode"] == "user" and body["authorized"] and body["login"] == "octocat"


def capture_transport():
    seen = []

    async def body():
        yield b"portal body"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # streaming content: MockTransport buffers plain bytes/str responses,
        # which marks the stream consumed before aiter_raw() can run
        return httpx.Response(200, content=body(), headers={
            "location": "https://8000-fake.example/next",
            "set-cookie": "a=1",
        })

    return httpx.MockTransport(handler), seen


async def test_portal_proxy_forwards_and_rewrites_location(tmp_path, monkeypatch):
    config = make_config(tmp_path, monkeypatch)
    transport, seen = capture_transport()
    sandbox = FakeSandbox()
    sandbox.traffic_headers = {"e2b-traffic-access-token": "tt"}
    provider = FakeProvider()
    provider.sandbox = sandbox
    thread = {"id": "t1", "sandbox_id": "sbx-1", "sandbox_state": "running"}
    router = create_web_router(
        FakeThreads(thread, credentials=None, provider=provider), None,
        http_client=httpx.AsyncClient(transport=transport),
    )
    app = FastAPI(); app.include_router(router)
    client = TestClient(app)

    resp = client.get("/portal/t1/8000/dashboard?x=1", follow_redirects=False)
    assert resp.status_code == 200
    assert resp.text == "portal body"
    req = seen[0]
    assert str(req.url) == "https://8000-fake.example/dashboard?x=1"
    assert req.headers["e2b-traffic-access-token"] == "tt"
    # the control plane's Host header is stripped; httpx sets the target's
    assert req.headers["host"] == "8000-fake.example"
    # Location rewritten to the portal namespace; cookies preserved
    assert resp.headers["location"] == "/portal/t1/8000/next"
    assert resp.headers["set-cookie"] == "a=1"

    # root path redirects into the portal namespace
    resp = client.get("/portal/t1/8000", follow_redirects=False)
    assert resp.status_code == 307 and resp.headers["location"] == "/portal/t1/8000/"

    # bad port / stopped sandbox
    assert client.get("/portal/t1/0/x").status_code == 400
    thread["sandbox_state"] = "killed"
    assert client.get("/portal/t1/8000/x").status_code == 409


async def test_web_auth_guards_portal_with_query_token(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "sekrit")
    from ankacloud import main as main_mod

    client = TestClient(main_mod.build_app())
    assert client.get("/portal/t1/8000/x").status_code == 401
    r = client.get("/portal/t1/8000/x?t=wrong").status_code
    assert r == 401
    # correct token passes the middleware (thread unknown -> 404, not 401)
    assert client.get("/portal/t1/8000/x?t=sekrit").status_code == 404