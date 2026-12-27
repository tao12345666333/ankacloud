"""Preflight for the memory callback URL configured for sandboxes.

Only two credential-free requests are made against the configured base URL:

* ``GET /api/memory/health`` — must answer 200 with ``{"ok": true}``; this
  proves the control plane is publicly reachable from outside its own network
  (a preview proxy that requires a traffic token answers 403 here);
* ``GET /api/memory/threads/preflight/v1/stats`` without credentials — must
  answer 401; this proves the application's memory authentication is in
  front of the callback, not bypassed by the proxy.

The URL is sanitized before it is used and before it is reported: userinfo,
query strings and fragments are refused rather than sent, so a provider
traffic token or other credential is never embedded in a URL or echoed in an
error message.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit, urlunsplit

import httpx

HEALTH_PATH = "/api/memory/health"
AUTH_PROBE_PATH = "/api/memory/threads/preflight/v1/stats"
PROBE_TIMEOUT = 10.0


def sanitize_callback_url(url: str) -> str:
    """``scheme://host[:port][/path]`` without userinfo, query or fragment."""
    value = (url or "").strip()
    if not value.startswith(("http://", "https://")):
        return ""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), "", ""))


def url_has_credentials(url: str) -> bool:
    """Whether a URL carries userinfo, a query string or a fragment."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    return bool(parts.username or parts.password or parts.query or parts.fragment)


def _is_loopback(url: str) -> bool:
    """Whether the URL points at this control plane itself (loopback/unspecified)."""
    try:
        host = (urlsplit((url or "").strip()).hostname or "").strip("[]").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _error(message: str, url: str, status: int | None = None) -> dict:
    out = {"ok": False, "url": url, "error": message}
    if status is not None:
        out["status"] = status
    return out


async def check_memory_callback(url: str, *, has_token: bool,
                                client: httpx.AsyncClient | None = None) -> dict:
    base = sanitize_callback_url(url)
    if not has_token:
        return {"ok": False, "url": base,
                "error": "memory API is disabled: set a memory token first"}
    if not base:
        return {"ok": False, "url": "",
                "error": "no valid memory callback URL configured (set Public URL or Memory API URL)"}
    if url_has_credentials(url):
        return _error("memory callback URL must not include credentials or a "
                      "query string/fragment", base)
    if _is_loopback(url):
        return _error("memory callback URL points at loopback/unspecified host; "
                      "sandboxes in other networks cannot reach it — use the "
                      "control plane's public URL", base)

    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    try:
        return await _probe(client, base)
    finally:
        if own_client:
            await client.aclose()


async def _probe(client: httpx.AsyncClient, base: str) -> dict:

    try:
        health = await client.get(base + HEALTH_PATH, timeout=PROBE_TIMEOUT,
                                  follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return _error(f"memory callback unreachable ({type(exc).__name__})", base)
    if health.status_code == 403:
        return _error("HTTP 403 from the memory callback: this preview port is not "
                      "publicly reachable (a provider traffic token is required); "
                      "enable public traffic for the port", base, 403)
    if health.status_code != 200:
        return _error(f"memory health endpoint returned HTTP {health.status_code}",
                      base, health.status_code)
    try:
        body = health.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("ok") is not True:
        return _error("HTTP 200 from the memory callback URL, but not an ankacloud "
                      "memory health response", base, 200)

    try:
        auth = await client.get(base + AUTH_PROBE_PATH, timeout=PROBE_TIMEOUT,
                                follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return _error(f"memory auth endpoint unreachable ({type(exc).__name__})", base)
    if auth.status_code == 503:
        return _error("HTTP 503 from the memory API: it is disabled at this URL "
                      "(is ANKACLOUD_MEMORY_TOKEN configured there?)", base, 503)
    if auth.status_code != 401:
        return _error(f"memory auth check returned HTTP {auth.status_code}; "
                      "expected HTTP 401 for an unauthenticated request",
                      base, auth.status_code)
    return {"ok": True, "url": base,
            "detail": "memory callback reachable (HTTP 200) and authentication "
                      "enforced (HTTP 401)"}
