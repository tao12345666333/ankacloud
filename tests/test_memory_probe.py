"""Memory callback preflight: health/auth probes and sanitized errors."""

import httpx
import pytest

from ankacloud.memory.probe import (
    AUTH_PROBE_PATH,
    HEALTH_PATH,
    check_memory_callback,
    sanitize_callback_url,
)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_sanitize_callback_url_drops_credentials_and_query():
    assert sanitize_callback_url("https://user:pass@Mem.Example:8443//") == \
        "https://mem.example:8443"
    assert sanitize_callback_url("https://cb.example/api/memory?token=secret#x") == \
        "https://cb.example/api/memory"
    assert sanitize_callback_url("cb.example") == ""
    assert sanitize_callback_url("") == ""


async def test_preflight_accepts_reachable_callback_with_auth_enforced():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == HEALTH_PATH:
            return httpx.Response(200, json={"ok": True})
        if request.url.path == AUTH_PROBE_PATH:
            return httpx.Response(401, json={"detail": "invalid memory token"})
        return httpx.Response(404)

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example/", client=client, has_token=True)
    assert res["ok"] is True
    assert res["url"] == "https://cb.example"
    # the auth probe is credential-free: no Authorization header is sent
    assert seen == [
        "https://cb.example/api/memory/health",
        "https://cb.example/api/memory/threads/preflight/v1/stats",
    ]


async def test_preflight_reports_preview_proxy_403_without_leaking_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="traffic token required: secret-traffic-token")

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example", client=client, has_token=True)
    assert res["ok"] is False
    assert res["status"] == 403
    assert "403" in res["error"] and "public" in res["error"]
    assert "secret-traffic-token" not in str(res)


async def test_preflight_reports_unreachable_callback_sanitized():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example", client=client, has_token=True)
    assert res["ok"] is False
    assert "unreachable" in res["error"]
    assert res["url"] == "https://cb.example"


async def test_preflight_refuses_credentials_in_url_without_sending_them():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    async with _client(handler) as client:
        res = await check_memory_callback(
            "https://user:pass@cb.example/?token=secret", client=client, has_token=True)
    assert res["ok"] is False
    assert calls == []
    assert res["url"] == "https://cb.example"
    assert "secret" not in str(res) and "pass@" not in str(res)


async def test_preflight_rejects_a_non_ankacloud_health_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == HEALTH_PATH:
            return httpx.Response(200, text="<html>login</html>")
        return httpx.Response(401)

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example", client=client, has_token=True)
    assert res["ok"] is False
    assert "not an ankacloud memory health response" in res["error"]


async def test_preflight_requires_memory_auth_to_be_enforced():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == HEALTH_PATH:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"user": {}})

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example", client=client, has_token=True)
    assert res["ok"] is False
    assert "expected HTTP 401" in res["error"]


async def test_preflight_reports_disabled_memory_api():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == HEALTH_PATH:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(503, json={"detail": "memory API disabled"})

    async with _client(handler) as client:
        res = await check_memory_callback("https://cb.example", client=client, has_token=True)
    assert res["ok"] is False
    assert res["status"] == 503
    assert "disabled" in res["error"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
    "http://0.0.0.0:8000", "http://[::]:8000",
])
async def test_preflight_rejects_loopback_callback_urls(url):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"ok": True})

    async with _client(handler) as client:
        res = await check_memory_callback(url, client=client, has_token=True)
    assert res["ok"] is False
    assert "loopback" in res["error"]
    assert called is False


@pytest.mark.parametrize("url,has_token,message", [
    ("https://cb.example", False, "memory token"),
    ("", True, "no valid memory callback URL"),
    ("not-a-url", True, "no valid memory callback URL"),
])
async def test_preflight_requires_configuration(url, has_token, message):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    async with _client(handler) as client:
        res = await check_memory_callback(url, client=client, has_token=has_token)
    assert res["ok"] is False
    assert message in res["error"]
    assert called is False
