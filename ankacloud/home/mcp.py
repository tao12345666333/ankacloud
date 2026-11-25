"""MCP tools for the home agent: the remote servers it was opted in to.

The home agent runs on the control plane host, so it gets MCP tools from
``home_agent_servers`` (enabled, http, opted in — never stdio, whose command
would run on that host) and calls them through ``mcp_client``. That keeps the
sandbox boundary for everything else: a thread's sandbox still connects to its
servers itself (``config.toml``, see ``mcp.py``); this module is the one place
where the control plane is the MCP client.

The tool surface is one tool per server (``mcp__<server>__<tool>``), like
ankaloop's naming for sandboxes, but the whole surface is rebuilt at the start
of every turn by ``HomeMcpService.refresh()`` — a server added, disabled or
edited applies to the next turn, and a server that is down at that moment just
contributes no tools instead of failing the turn.

The name is deliberately *not* one ankaloop recognizes as an MCP tool: for
``mcp__*`` ankaloop's executor dispatches through its own ``mcp_registry`` and
``config.servers`` (the sandbox path), which on the control plane is empty and
would reject every call. A ``home_mcp__<server>__<tool>`` name is an ordinary
registry tool, so it runs here; the description still names the server.

Tool arguments are forwarded as the model sent them; the server's own JSON
schema is the contract (the same one ankaloop hands to sandboxes).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from ankaloop.mcp_naming import sanitize_function_name
from ankaloop.tools import BaseTool, ToolResult

from ..mcp import home_agent_servers
from ..mcp_client import call_remote_tool, list_remote_tools
from ..store import Store

logger = logging.getLogger(__name__)

# One listing call per server per turn; a server slower than this is treated
# as down for that turn rather than stalling it.
# Model-facing prefix; see the module docstring for why it is not ``mcp__``.
HOME_MCP_PREFIX = "home_mcp__"
DISCOVERY_TIMEOUT = 10.0
CALL_TIMEOUT = 120.0


class RemoteMcpTool(BaseTool):
    """One tool of one remote MCP server, callable from a tool worker thread."""

    def __init__(self, server: dict, tool: dict[str, Any], loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self.server = server
        self.remote_name = str(tool.get("name") or "tool")
        self._name = sanitize_function_name(
            f"{HOME_MCP_PREFIX}{server['name']}__{self.remote_name}", fallback="home_mcp")
        description = str(tool.get("description") or "").strip()
        self._description = f"[MCP {server['name']}] {description}".rstrip()
        schema = tool.get("inputSchema") or {"type": "object"}
        self._parameters = schema if isinstance(schema, dict) else {"type": "object"}
        self._loop = loop

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    def get_parameters_schema(self) -> dict[str, Any]:
        return self._parameters

    def execute(self, **kwargs: Any) -> ToolResult:
        # Tools run in ankaloop's sync worker threads; the MCP client is async.
        future = asyncio.run_coroutine_threadsafe(
            call_remote_tool(self.server["url"], self.remote_name, kwargs,
                             self.server.get("headers") or {}, timeout=CALL_TIMEOUT),
            self._loop,
        )
        try:
            response = future.result(timeout=CALL_TIMEOUT + 30)
        except Exception as exc:  # noqa: BLE001 — a failed call is tool output, not a crash
            return ToolResult(success=False, content="", error=f"MCP call failed: {exc}")
        content = "\n\n".join(
            str(item.get("text", "")) for item in response.get("content") or []
            if isinstance(item, dict) and item.get("type") == "text"
        )
        if not content and response.get("structuredContent") is not None:
            content = json.dumps(response["structuredContent"], ensure_ascii=False)
        if response.get("is_error"):
            return ToolResult(success=False, content=content, error=content or "MCP tool error")
        return ToolResult(success=True, content=content)


class HomeMcpService:
    """Owns the home agent's remote MCP tools and rebuilds them each turn."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._tools: dict[str, RemoteMcpTool] = {}

    def servers(self) -> list[dict]:
        return home_agent_servers(self.store)

    @property
    def tools(self) -> list[BaseTool]:
        return list(self._tools.values())

    async def refresh(self) -> None:
        """Re-list every opted-in server's tools (start of a home agent turn)."""
        loop = asyncio.get_running_loop()
        servers = self.servers()
        found = await asyncio.gather(
            *(list_remote_tools(s["url"], s.get("headers") or {}, timeout=DISCOVERY_TIMEOUT)
              for s in servers),
            return_exceptions=True,
        )
        tools: dict[str, RemoteMcpTool] = {}
        for server, result in zip(servers, found):
            if isinstance(result, BaseException):
                logger.warning("home agent: MCP server %s unavailable: %r", server["name"], result)
                continue
            for tool in result:
                candidate = RemoteMcpTool(server, tool, loop)
                if candidate.name in tools:  # two servers whose names sanitize alike
                    continue
                tools[candidate.name] = candidate
        self._tools = tools
