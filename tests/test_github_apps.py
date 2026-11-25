"""GitHub App repos -> projects: /api/github/repos + /api/github/import-repos."""

import base64
import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FakeProvider

from ankacloud.config import Config
from ankacloud.github.apps import AppInstallation, AppRepos, GitHubReposUnavailable, app_jwt, import_projects, list_app_repos
from ankacloud.github.credentials import Token
from ankacloud.projects import ProjectService
from ankacloud.store import Store
from ankacloud.web.routes import create_web_router


def _repo(full_name, *, private=False, branch="main"):
    return {"full_name": full_name, "repo_url": f"https://github.com/{full_name}",
            "default_branch": branch, "private": private}


def github_transport(*, installations):
    """MockTransport acting as api.github.com for user-token repo listing.

    Real response shapes: ``GET /user/installations`` answers
    ``{"total_count": N, "installations": [...]}`` and
    ``GET /user/installations/{id}/repositories`` answers
    ``{"total_count": N, "repositories": [...]}``.
    """
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = request.url.path
        if url == "/user/installations":
            return httpx.Response(200, json={"total_count": len(installations), "installations": installations})
        for inst in installations:
            if url == f"/user/installations/{inst['id']}/repositories":
                repos = inst["repos"]
                return httpx.Response(200, json={"total_count": len(repos), "repositories": repos})
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handler), seen


def _config(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Config()


INSTALLATIONS = [{
    "id": 11,
    "account": {"login": "octocat"},
    "repository_selection": "selected",
    "html_url": "https://github.com/settings/installations/11",
    "repos": [_repo("octocat/ankacloud", private=True), _repo("octocat/blog", branch="trunk")],
}, {
    "id": 12,
    "account": {"login": "other"},
    "repository_selection": "selected",
    "html_url": "https://github.com/settings/installations/12",
    "repos": [_repo("other/tools")],
}]


async def test_list_app_repos_through_user_token(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    transport, seen = github_transport(installations=INSTALLATIONS)
    found = await list_app_repos(config, Token(value="ghu_x"), transport=transport)
    assert [i.id for i in found.installations] == [11, 12]
    assert {r["full_name"] for r in found.repos} == {"octocat/ankacloud", "octocat/blog", "other/tools"}
    assert all(req.headers["authorization"] == "Bearer ghu_x" for req in seen)
    assert found.links()["manage_urls"] == [
        "https://github.com/settings/installations/11",
        "https://github.com/settings/installations/12",
    ]


async def test_list_app_repos_requires_a_credential(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    with pytest.raises(GitHubReposUnavailable):
        await list_app_repos(config, None)


async def test_list_app_repos_via_app_jwt(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    config = _config(tmp_path, monkeypatch, GITHUB_APP_ID="42", GITHUB_APP_PRIVATE_KEY=pem)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/app/installations":
            return httpx.Response(200, json=[{"id": 7, "account": {"login": "octocat"},
                                              "repository_selection": "all"}])
        if request.url.path == "/app/installations/7/repositories":
            return httpx.Response(200, json={"total_count": 1, "repositories": [_repo("octocat/ankacloud")]})
        return httpx.Response(404)

    found = await list_app_repos(config, None, transport=httpx.MockTransport(handler))
    assert [r["full_name"] for r in found.repos] == ["octocat/ankacloud"]
    assert all(r.headers["authorization"].startswith("Bearer ey") for r in seen)


def test_app_jwt_is_rs256_signed():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    header, payload, _ = app_jwt("42", pem).split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(header)))["alg"] == "RS256"
    claims = json.loads(base64.urlsafe_b64decode(pad(payload)))
    assert claims["iss"] == "42" and claims["exp"] - claims["iat"] <= 600


def test_import_projects_creates_skips_and_reports_missing(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    projects = ProjectService(store)
    repos = [_repo("octocat/ankacloud", private=True), _repo("octocat/blog", branch="trunk")]
    result = import_projects(projects, ["octocat/ankacloud", "octocat/blog", "octocat/gone"], repos)
    assert [p["name"] for p in result["created"]] == ["octocat/ankacloud", "octocat/blog"]
    assert result["missing"] == ["octocat/gone"] and result["skipped"] == []
    blog = store.get_project_by_name("octocat/blog")
    assert blog["repo_url"] == "https://github.com/octocat/blog" and blog["default_branch"] == "trunk"
    # idempotent: re-running after granting more repos must not fail
    again = import_projects(projects, ["octocat/ankacloud"], repos)
    assert again["created"] == [] and again["skipped"] == ["octocat/ankacloud"]


def _client(tmp_path, monkeypatch, app_repos, seed=None):
    config = _config(tmp_path, monkeypatch)
    store = Store(config.db_path)
    projects = ProjectService(store)
    if seed is not None:
        projects.create(seed)
    threads = SimpleNamespace(runner=SimpleNamespace(credentials=None, provider=FakeProvider()))
    router = create_web_router(threads, projects, app_repos=app_repos)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), store


async def test_github_repos_endpoint_marks_existing_projects(tmp_path, monkeypatch):
    async def app_repos():
        return AppRepos(
            installations=[AppInstallation(id=11, account="octocat", repository_selection="selected",
                                           html_url="https://github.com/settings/installations/11")],
            repos=[_repo("octocat/ankacloud", private=True), _repo("octocat/blog")],
        )

    client, _ = _client(tmp_path, monkeypatch, app_repos,
                        seed={"name": "octocat/ankacloud", "repo_url": "https://github.com/octocat/ankacloud"})
    body = client.get("/api/github/repos").json()
    by_name = {r["full_name"]: r for r in body["repos"]}
    assert by_name["octocat/ankacloud"]["project_id"]
    assert by_name["octocat/blog"]["project_id"] is None
    assert body["manage_urls"] == ["https://github.com/settings/installations/11"]
    assert body["install_url"] is None  # no slug configured


async def test_github_repos_endpoint_unavailable_is_409(tmp_path, monkeypatch):
    async def app_repos():
        raise GitHubReposUnavailable("GitHub not connected")

    client, _ = _client(tmp_path, monkeypatch, app_repos)
    resp = client.get("/api/github/repos")
    assert resp.status_code == 409 and "not connected" in resp.json()["detail"]


async def test_import_repos_endpoint(tmp_path, monkeypatch):
    async def app_repos():
        return AppRepos(repos=[_repo("octocat/blog", branch="trunk")])

    client, store = _client(tmp_path, monkeypatch, app_repos)
    assert client.post("/api/github/import-repos", json={}).status_code == 400
    body = client.post("/api/github/import-repos", json={"repos": ["octocat/blog", "octocat/nope"]}).json()
    assert [p["name"] for p in body["created"]] == ["octocat/blog"]
    assert body["missing"] == ["octocat/nope"]
    assert store.get_project_by_name("octocat/blog")["default_branch"] == "trunk"
