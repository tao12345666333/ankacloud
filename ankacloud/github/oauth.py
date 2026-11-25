"""GitHub App user-token OAuth (docs/PROJECTS.md §4.2/§9.2).

``GET /auth/github/start``  -> 302 to GitHub's authorize page (state in memory)
``GET /auth/github/callback`` -> exchange code for a ``ghu_`` user-to-server
token + ``ghr_`` refresh token, fetch the identity, store everything in
``${ANKACLOUD_CONFIG_DIR}/github_user_token.json`` (0600), 302 back to the
web UI.

Both paths live outside ``/api/`` so the bearer middleware does not guard
them; CSRF is handled by the single-use state parameter (single user).

``redirect_uri`` is deliberately NOT sent: GitHub then uses the callback URL
registered on the App itself, which avoids the "redirect_uri mismatch" class
of bugs when ``ANKACLOUD_PUBLIC_URL`` differs by a trailing slash.
"""

import json
import logging
import os
import secrets
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from ..config import Config

logger = logging.getLogger(__name__)

GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_ACCESS_TOKEN = "https://github.com/login/oauth/access_token"
GITHUB_API = "https://api.github.com"
STATE_TTL_SECONDS = 600
TOKEN_FILE = "github_user_token.json"
DEFAULT_TOKEN_TTL = 28800  # GitHub: user-to-server tokens live 8 hours


def token_file_path(config: Config) -> Path:
    return Path(config.config_dir).expanduser() / TOKEN_FILE


def load_token_file(config: Config) -> dict | None:
    try:
        data = json.loads(token_file_path(config).read_text())
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        logger.warning("github token file unreadable; ignoring", exc_info=True)
        return None
    return data if isinstance(data, dict) and data.get("access_token") else None


def write_token_file(config: Config, data: dict) -> None:
    path = token_file_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_CREAT|O_TRUNC with mode 0600 up front: no umask window where the
    # token file is world-readable between write_text and chmod.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data, indent=2))


def create_oauth_router(config: Config, *, transport: httpx.AsyncBaseTransport | None = None) -> APIRouter:
    if not (config.github_app_client_id and config.github_app_client_secret):
        raise ValueError("GitHub App client id/secret not configured")
    router = APIRouter(tags=["auth"])
    # state -> issued_at; single-use, 10-minute TTL
    states: dict[str, float] = {}

    def _client() -> httpx.AsyncClient:
        kwargs: dict = {"timeout": 15}
        if transport is not None:
            kwargs["transport"] = transport
        return httpx.AsyncClient(**kwargs)

    @router.get("/auth/github/start")
    async def start(request: Request):
        # Guarded like /portal when a web token is set: only the owner may
        # mint OAuth states. /auth/github/callback stays open on purpose —
        # its single-use state is the proof the flow was started here; an
        # attacker cannot swap identities without a state minted by /start.
        if config.web_token:
            auth = request.headers.get("Authorization", "")
            if auth != f"Bearer {config.web_token}" and request.query_params.get("t") != config.web_token:
                from fastapi.responses import JSONResponse

                return JSONResponse(status_code=401, content={"detail": "invalid token"})
        now = time.time()
        for key, issued in list(states.items()):
            if now - issued > STATE_TTL_SECONDS:
                del states[key]
        state = secrets.token_urlsafe(24)
        states[state] = now
        return RedirectResponse(
            f"{GITHUB_AUTHORIZE}?client_id={config.github_app_client_id}&state={state}"
        )

    @router.get("/auth/github/callback")
    async def callback(code: str = "", state: str = ""):
        back = f"{config.public_url or ''}/#github=error"
        issued = states.pop(state, None) if state else None
        if issued is None or time.time() - issued > STATE_TTL_SECONDS or not code:
            # Unknown/expired/replayed state: do not echo details to the URL.
            return RedirectResponse(back)
        try:
            async with _client() as client:
                resp = await client.post(
                    GITHUB_ACCESS_TOKEN,
                    json={
                        "client_id": config.github_app_client_id,
                        "client_secret": config.github_app_client_secret,
                        "code": code,
                    },
                    headers={"Accept": "application/json"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("error") or not payload.get("access_token"):
                    logger.warning("oauth token exchange failed: %s", payload.get("error"))
                    return RedirectResponse(back)
                me_resp = await client.get(
                    GITHUB_API + "/user",
                    headers={"Authorization": f"Bearer {payload['access_token']}"},
                )
                me_resp.raise_for_status()
                me = me_resp.json()
        except Exception:
            logger.exception("github oauth callback failed")
            return RedirectResponse(back)
        refresh_ttl = int(payload.get("refresh_token_expires_in") or 0)
        write_token_file(config, {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token"),
            "expires_at": time.time() + int(payload.get("expires_in") or DEFAULT_TOKEN_TTL),
            "refresh_expires_at": time.time() + refresh_ttl if refresh_ttl else None,
            "login": me.get("login"),
            "name": me.get("name") or me.get("login"),
            "email": me.get("email") or f"{me.get('id')}+{me.get('login')}@users.noreply.github.com",
        })
        logger.info("github user token stored for %s", me.get("login"))
        return RedirectResponse(f"{config.public_url or ''}/#github=ok")

    return router