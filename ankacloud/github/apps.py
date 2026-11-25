"""GitHub App installation listing + "import repositories as projects".

The user token (§4.2) only reaches the repos the App installation was granted
(``repository_selection=selected``); adding a repo is therefore two steps:
grant it to the installation on GitHub, then create the project here. This
module serves the second step:

``GET /api/github/repos``          repos the App can reach, plus links to the
                                   installation's settings / install page
``POST /api/github/import-repos``  create one project per repo name (missing
                                   repos of the install's *default branch*)

Listing installation repos through the user token (``GET
/user/installations`` -> ``GET /user/installations/{id}/repositories``) needs
no extra credential and always matches what the token can push to, so it is
preferred. Without it (PAT-only setups) the App id + private key mint a
one-minute JWT (``GET /app/installations`` -> ``GET
/app/installations/{id}/repositories``); the JWT never leaves the control
plane.
"""

import base64
import json
import logging
import time
from dataclasses import dataclass, field

import httpx

from ..config import Config
from ..projects import ProjectError, ProjectService
from .credentials import Token

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
APP_SETTINGS_URL = "https://github.com/settings/apps"
APP_INSTALL_URL = "https://github.com/apps"

REPO_URL = "https://github.com/{full_name}"
ACCEPT = "application/vnd.github+json"


class GitHubReposUnavailable(Exception):
    """The control plane cannot list the App's repos (no token, or no App id/key)."""


@dataclass
class AppInstallation:
    id: int
    account: str | None = None
    repository_selection: str | None = None
    html_url: str | None = None


@dataclass
class AppRepos:
    app_slug: str | None = None
    installations: list[AppInstallation] = field(default_factory=list)
    repos: list[dict] = field(default_factory=list)

    def links(self) -> dict:
        """Where the user goes on GitHub to grant more repos / install the App."""
        manage = [i.html_url for i in self.installations if i.html_url]
        if not manage and self.app_slug:
            manage = [f"{APP_SETTINGS_URL}/{self.app_slug}/installations"]
        return {
            "install_url": f"{APP_INSTALL_URL}/{self.app_slug}/installations/new" if self.app_slug else None,
            "manage_urls": manage,
        }


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str, private_key: str, *, now: float | None = None) -> str:
    """RS256-signed App JWT (exp <= 10 min, iat backdated for clock skew)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    issued = int(now if now is not None else time.time()) - 60
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({"iat": issued, "exp": issued + 540, "iss": app_id}).encode())
    signing_input = f"{header}.{payload}".encode()
    key = serialization.load_pem_private_key(private_key.encode(), password=None)
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def _http(auth: str, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    kwargs: dict = {}
    if transport is not None:
        kwargs["transport"] = transport
    return httpx.AsyncClient(
        base_url=GITHUB_API, headers={"Accept": ACCEPT, "Authorization": f"Bearer {auth}"},
        timeout=15, **kwargs,
    )


async def _paginate(client: httpx.AsyncClient, url: str, *, key: str | None = None) -> list[dict]:
    """Collect every page of a GitHub list endpoint, following Link headers.

    Some of these endpoints wrap the array in an envelope, e.g. ``GET
    /user/installations`` answers ``{"total_count": N, "installations":
    [...]}``; ``key`` names the array inside it (``GET /app/installations``
    answers a bare array and needs no key).
    """
    items: list[dict] = []
    while url:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        if key is not None:
            data = data[key]
        items.extend(data)
        url = resp.links.get("next", {}).get("url")
    return items


def _repo_entry(repo: dict) -> dict:
    return {
        "full_name": repo["full_name"],
        "repo_url": REPO_URL.format(full_name=repo["full_name"]),
        "default_branch": repo.get("default_branch") or "main",
        "private": bool(repo.get("private")),
    }


async def list_app_repos(config: Config, token: Token | None,
                         *, transport: httpx.AsyncBaseTransport | None = None) -> AppRepos:
    if token is not None:
        async with _http(token.value, transport) as client:
            installations = await _paginate(client, "/user/installations", key="installations")
            repos: list[dict] = []
            for inst in installations:
                repos.extend(await _paginate(
                    client, f"/user/installations/{inst['id']}/repositories", key="repositories"))
        return AppRepos(
            installations=[
                AppInstallation(
                    id=inst["id"],
                    account=(inst.get("account") or {}).get("login"),
                    repository_selection=inst.get("repository_selection"),
                    html_url=inst.get("html_url"),
                )
                for inst in installations
            ],
            repos=[_repo_entry(r) for r in repos],
        )
    if config.github_app_id and config.github_app_private_key:
        async with _http(app_jwt(config.github_app_id, config.github_app_private_key), transport) as client:
            installations = await _paginate(client, "/app/installations")
            repos = []
            for inst in installations:
                repos.extend(await _paginate(
                    client, f"/app/installations/{inst['id']}/repositories", key="repositories"))
        return AppRepos(
            installations=[
                AppInstallation(
                    id=inst["id"],
                    account=(inst.get("account") or {}).get("login"),
                    repository_selection=inst.get("repository_selection"),
                    html_url=inst.get("html_url"),
                )
                for inst in installations
            ],
            repos=[_repo_entry(r) for r in repos],
        )
    raise GitHubReposUnavailable(
        "GitHub not connected (authorize the App) and GITHUB_APP_ID/GITHUB_APP_PRIVATE_KEY not set"
    )


def import_projects(projects: ProjectService, names: list[str], repos: list[dict]) -> dict:
    """Create a project per repo name; names not in ``repos`` are reported back.

    Names already used by a project are skipped (not an error): re-running the
    import after granting more repos must not fail on the earlier ones.
    """
    by_name = {r["full_name"].lower(): r for r in repos}
    existing = {p["name"].lower() for p in projects.list()}
    created: list[dict] = []
    skipped: list[str] = []
    missing: list[str] = []
    for raw in names:
        name = (raw or "").strip()
        if not name:
            continue
        repo = by_name.get(name.lower())
        if repo is None:
            missing.append(name)
            continue
        # Project names are unique and become the thread's ANKACLOUD_PROJECT;
        # "owner/repo" keeps two same-named repos apart.
        project_name = repo["full_name"]
        if project_name.lower() in existing:
            skipped.append(project_name)
            continue
        try:
            project = projects.create({
                "name": project_name,
                "repo_url": repo["repo_url"],
                "default_branch": repo.get("default_branch") or "main",
            })
        except ProjectError as exc:
            raise ProjectError(exc.status, f"{project_name}: {exc.detail}") from None
        existing.add(project_name.lower())
        created.append(project)
    return {"created": created, "skipped": skipped, "missing": missing}
