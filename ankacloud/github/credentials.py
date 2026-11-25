"""GitHub credentials: where the control plane gets a token for a project.

P1 ships only ``PatCredentials`` (a PAT from ``GITHUB_TOKEN``, §4.2 "调试"
row). P2 adds user-token OAuth + refresh; P3 installation tokens. The token
value never leaves the control plane except into E2B Secrets (§4.1).
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from .oauth import (
    DEFAULT_TOKEN_TTL,
    GITHUB_ACCESS_TOKEN,
    load_token_file,
    write_token_file,
)
from ..config import Config

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"


@dataclass
class Token:
    value: str
    expires_at: float | None = None
    login: str | None = None
    name: str | None = None
    email: str | None = None


class GitHubCredentials(Protocol):
    async def token_for(self, project: dict | None) -> Token | None: ...


class PatCredentials:
    """Personal access token from ``GITHUB_TOKEN``.

    Identity (login/name/email) is fetched once from ``GET /user``; a failure
    there only warns — clone/push still work, git identity then falls back to
    ``GIT_AUTHOR_NAME``/``GIT_AUTHOR_EMAIL`` config.
    """

    def __init__(self, token: str) -> None:
        self._token = token
        self._identity: Token | None = None

    async def token_for(self, project: dict | None = None) -> Token | None:
        if not self._token:
            return None
        if self._identity is None:
            self._identity = Token(value=self._token)
            try:
                async with httpx.AsyncClient(
                    base_url=GITHUB_API,
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=15,
                ) as client:
                    resp = await client.get("/user")
                    resp.raise_for_status()
                    me = resp.json()
                self._identity = Token(
                    value=self._token,
                    login=me.get("login"),
                    name=me.get("name") or me.get("login"),
                    email=me.get("email") or f"{me.get('id')}+{me.get('login')}@users.noreply.github.com",
                )
                logger.info("github PAT identity: %s", self._identity.login)
            except Exception as exc:
                logger.warning("GET /user failed (%r); proceeding without git identity", exc)
        return self._identity


class GitHubAuthRequired(Exception):
    """User token expired and refresh failed — the user must re-authorize."""


class UserTokenCredentials:
    """GitHub App user-to-server token (§4.2, §9.2).

    ``ghu_`` tokens live 8h; ``ghr_`` refresh tokens 6 months. State lives in
    ``${ANKACLOUD_CONFIG_DIR}/github_user_token.json`` (written by
    ``oauth.create_oauth_router``'s callback). ``token_for`` returns ``None``
    while the App is configured but not yet authorized — the resolver then
    falls back to a PAT — and raises :class:`GitHubAuthRequired` when the
    stored token is stale and refresh fails.
    """

    REFRESH_MARGIN = 900  # refresh 15 min before expiry (§9.2)

    def __init__(self, config: Config, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock=time.time) -> None:
        self._config = config
        self._transport = transport
        self._clock = clock
        # GitHub refresh tokens rotate (single use); two concurrent refreshes
        # would invalidate each other and surface as a false "re-authorize".
        # Runner (resume) and reconciler (tick) can race, so serialize.
        self._lock = asyncio.Lock()

    # -- file-backed state ------------------------------------------------

    def _load(self) -> dict | None:
        return load_token_file(self._config)

    def authorized(self) -> bool:
        return self._load() is not None

    def expires_soon(self, margin: int | None = None) -> bool:
        data = self._load()
        if not data:
            return False
        expires_at = data.get("expires_at")
        if not expires_at:
            return False
        return expires_at - self._clock() < (self.REFRESH_MARGIN if margin is None else margin)

    def refresh_expired(self) -> bool:
        """Refresh token itself expired (6 months) — re-authorize required."""
        data = self._load()
        if not data:
            return False
        rt = data.get("refresh_expires_at")
        return bool(rt) and rt - self._clock() < 0

    # -- GitHubCredentials ------------------------------------------------

    async def token_for(self, project: dict | None = None) -> Token | None:
        data = self._load()
        if not data:
            return None
        if self.expires_soon():
            return await self.refresh()
        return Token(
            value=data["access_token"],
            expires_at=data.get("expires_at"),
            login=data.get("login"),
            name=data.get("name"),
            email=data.get("email"),
        )

    async def refresh(self) -> Token:
        """Exchange the refresh token for a new access token (both rotate).

        Serialized: a concurrent caller that awaits the lock re-checks expiry
        first and returns the already-refreshed token instead of burning the
        (single-use) refresh token a second time.
        """
        async with self._lock:
            data = self._load()
            if not data or not data.get("refresh_token"):
                raise GitHubAuthRequired("no user token file / refresh token")
            if self.refresh_expired():
                raise GitHubAuthRequired("refresh token expired; re-authorize")
            if not self.expires_soon():
                # Another coroutine refreshed while we waited on the lock.
                return await self.token_for(None)
            kwargs: dict = {"timeout": 15}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    GITHUB_ACCESS_TOKEN,
                    json={
                        "client_id": self._config.github_app_client_id,
                        "client_secret": self._config.github_app_client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": data["refresh_token"],
                    },
                    headers={"Accept": "application/json"},
                )
                if resp.status_code in (400, 401) or resp.json().get("error"):
                    logger.warning("github token refresh failed: %s %s", resp.status_code, resp.text[:200])
                    raise GitHubAuthRequired("refresh rejected; re-authorize")
                resp.raise_for_status()
                payload = resp.json()
            if not payload.get("access_token"):
                raise GitHubAuthRequired(f"refresh returned no token: {payload.get('error')}")
            new_data = {
                **data,
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token") or data["refresh_token"],
                "expires_at": self._clock() + int(payload.get("expires_in") or DEFAULT_TOKEN_TTL),
            }
            refresh_ttl = int(payload.get("refresh_token_expires_in") or 0)
            if refresh_ttl:
                new_data["refresh_expires_at"] = self._clock() + refresh_ttl
            write_token_file(self._config, new_data)
            return await self.token_for(None)

    def status(self) -> dict:
        data = self._load()
        if not data:
            return {"mode": "user", "authorized": False}
        return {
            "mode": "user",
            "authorized": True,
            "login": data.get("login"),
            "expires_at": data.get("expires_at"),
            "refresh_expires_at": data.get("refresh_expires_at"),
        }


class CredentialsResolver:
    """Picks the credential per §9.2: user token (if authorized) -> PAT -> none.

    The check happens per call, so completing OAuth in the web UI takes
    effect without restarting the control plane.
    """

    def __init__(self, user: UserTokenCredentials | None = None,
                 pat: PatCredentials | None = None) -> None:
        self.user = user
        self.pat = pat

    async def token_for(self, project: dict | None = None) -> Token | None:
        if self.user is not None:
            token = await self.user.token_for(project)
            if token is not None:
                return token
        if self.pat is not None:
            return await self.pat.token_for(project)
        return None

    def status(self) -> dict:
        if self.user is not None:
            status = self.user.status()
            if status.get("authorized"):
                return status
            # App configured but not authorized yet: surface the reconnect
            # entry point; a PAT may still be serving in the meantime.
            status["fallback"] = "pat" if self.pat is not None else "none"
            return status
        if self.pat is not None:
            pat_status = self.pat._identity
            return {"mode": "pat", "login": pat_status.login if pat_status else None}
        return {"mode": "none"}

    # -- rotation hooks (§9.2): the runner and reconciler probe these to
    # decide whether the shared user token needs a refresh + secret update.

    def expires_soon(self, margin: int | None = None) -> bool:
        return self.user is not None and self.user.expires_soon(margin)

    async def refresh(self) -> Token:
        if self.user is None:
            raise GitHubAuthRequired("no GitHub App configured")
        return await self.user.refresh()