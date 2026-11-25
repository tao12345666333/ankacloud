"""Control-plane MCP client: list a remote server's tools (health checks only).

Agents do not get their MCP tools from here. The sandbox's own ankaloop
connects to the servers rendered into its ``config.toml`` (``mcp.py``), so
this module only exists so the web UI can answer "is this server up, and what
does it offer?" without starting a thread.

The SDK is the official ``mcp`` package ankaloop already depends on, and its
``Client`` negotiates the protocol version by itself: ``mode="auto"`` (the
default) probes ``server/discover`` and falls back to the ``initialize``
handshake, so one call covers the stateless 2026-07-28 revision and every
older server. Nothing here keeps a session between calls — the 2026-07-28
revision removed ``Mcp-Session-Id`` and the handshake precisely so a listing
is a self-contained request.
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from .mcp import DEFAULT_PROBE_TIMEOUT


async def _list(url: str, headers: dict[str, str], timeout: float) -> list[dict[str, Any]]:
    # httpx2 is the HTTP stack the SDK's own transports use; the client is
    # entered here so it is closed with the transport.
    http = create_mcp_http_client(headers=headers)
    client = Client(streamable_http_client(url, http_client=http), read_timeout_seconds=timeout)
    async with http, client:
        listing = await client.list_tools()
        tools = []
        for tool in listing.tools:
            schema = tool.input_schema
            if hasattr(schema, "model_dump"):
                schema = schema.model_dump(by_alias=True, exclude_none=True)
            tools.append({"name": tool.name, "description": tool.description or "", "inputSchema": schema})
        return tools


async def list_remote_tools(url: str, headers: dict[str, str] | None = None,
                            timeout: float = DEFAULT_PROBE_TIMEOUT) -> list[dict[str, Any]]:
    """Tools of a Streamable HTTP MCP server, or raise with why it failed.

    The SDK runs a task group around the transport and reports every failure
    as an ``ExceptionGroup``; the innermost message is the useful one, so it
    is unwrapped here rather than shown to the user as a group repr.
    """
    try:
        return await asyncio.wait_for(_list(url, dict(headers or {}), timeout), timeout=timeout + 5)
    except BaseExceptionGroup as group:
        raise _innermost(group) from None


async def _call(url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any],
                timeout: float) -> dict[str, Any]:
    http = create_mcp_http_client(headers=headers)
    client = Client(streamable_http_client(url, http_client=http), read_timeout_seconds=timeout)
    async with http, client:
        result = await client.call_tool(tool, arguments)
        content = []
        for item in result.content or []:
            if hasattr(item, "model_dump"):
                content.append(item.model_dump(by_alias=True, exclude_none=True))
            elif isinstance(item, dict):
                content.append(item)
        return {
            "is_error": bool(getattr(result, "is_error", False)),
            "content": content,
            "structuredContent": getattr(result, "structured_content", None),
        }


async def call_remote_tool(url: str, tool: str, arguments: dict[str, Any],
                           headers: dict[str, str] | None = None,
                           timeout: float = DEFAULT_PROBE_TIMEOUT) -> dict[str, Any]:
    """Call one tool of a Streamable HTTP MCP server.

    Returns the result's content blocks and error flag; a tool that reports an
    error is a normal result (``is_error``), only a broken connection raises.
    """
    try:
        return await asyncio.wait_for(_call(url, dict(headers or {}), tool, arguments, timeout),
                                      timeout=timeout + 5)
    except BaseExceptionGroup as group:
        raise _innermost(group) from None


def _innermost(group: BaseExceptionGroup) -> BaseException:
    exc: BaseException = group
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc
