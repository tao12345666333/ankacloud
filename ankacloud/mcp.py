"""McpService: MCP servers are rows, the sandbox config.toml is where they land.

A thread's agent runs ``anka serve`` inside its sandbox, and ankaloop spawns or
connects to MCP servers itself (``[servers.<name>]`` in ``config.toml``, one
entry per server, stdio or Streamable HTTP). So MCP servers are control-plane
data that the per-thread ``config.toml`` render carries into the sandbox: a
sandbox never learns about a server before the control plane decided to give
it one, and the servers it runs with are the ones it was created with.

Which servers a thread gets (``resolve_mcp_servers``):

- nothing bound → every enabled server;
- otherwise the bound ones that are still enabled (a deleted or disabled
  server silently drops out, and the next creation stops carrying it).

``config.toml`` is rendered once, when the sandbox is created, and is not
rewritten on resume: an edit here reaches new sandboxes only, never one that
is already running or paused (a paused sandbox resumes with the servers — and
the secrets — it started with; docs/DESIGN.md §9).

The one other MCP client is the home agent's: ``home_agent_servers`` are the
enabled http servers opted in with ``home_agent``, which it calls through
``mcp_client`` (``home/mcp.py``). stdio is never offered to it — that command
would run on the control plane host.

Validation and error → HTTP status mapping live here so the web routes and the
home agent's tools share one implementation. Like project env and provider
keys, ``env`` / ``headers`` values are stored plaintext in SQLite and always
returned masked: a header value is where an MCP server's bearer token lives.
"""

import json
import re
import uuid

from .store import DuplicateMcpServerName, Store

# Model-facing tools are named ``mcp__<server>__<tool>`` and providers cap a
# function name at 64 characters, so the server name must stay short and
# provider-safe on its own (ankaloop sanitizes whatever it gets, but a name
# that needs sanitizing produces aliases the user cannot predict).
SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TRANSPORTS = ("stdio", "http")

# A server whose one listing call takes longer than this is treated as down
# for the health check; ankaloop's own per-call budget is far longer.
DEFAULT_PROBE_TIMEOUT = 20.0


class McpError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def validate_server_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not SERVER_NAME_RE.match(name):
        raise McpError(
            400,
            "server name must be lowercase letters, digits, '-' or '_' (1-32 chars, "
            "starting with a letter or digit): it becomes the mcp__<name>__<tool> prefix",
        )
    return name


def mask_mcp_server(server: dict) -> dict:
    """Return a copy with env/header values replaced by their lengths."""
    out = dict(server)
    out["env"] = {k: {"len": len(v)} for k, v in (server.get("env") or {}).items()}
    out["headers"] = {k: {"len": len(v)} for k, v in (server.get("headers") or {}).items()}
    return out


def resolve_mcp_servers(store: Store, thread: dict | None) -> list[dict]:
    """The enabled servers a thread's sandbox gets, sorted by name."""
    enabled = {s["name"]: s for s in store.list_mcp_servers() if s["enabled"]}
    bound = list((thread or {}).get("mcp_servers") or [])
    if not bound:
        return [enabled[name] for name in sorted(enabled)]
    return [enabled[name] for name in bound if name in enabled]


def home_agent_servers(store: Store) -> list[dict]:
    """Remote servers the home agent may call: enabled, http, opted in.

    stdio servers never qualify. The home agent runs on the control plane
    host, so a stdio server would mean running an arbitrary command there —
    outside the sandbox boundary every other MCP server lives behind. A remote
    server only brings back tool output, which is treated like any other
    untrusted text, so it can be offered deliberately and per server.
    """
    return [s for s in store.list_mcp_servers()
            if s["enabled"] and s["home_agent"] and s["transport"] == "http"]


def _str_list(value, key: str) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        # The web form posts one argument per line.
        value = [line for line in value.splitlines()]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise McpError(400, f"{key} must be a list of strings")
    return [v for v in value if v != ""]


def _str_map(value, key: str) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise McpError(400, f"{key} must be an object of name -> value")
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip():
            raise McpError(400, f"{key} names must be non-empty strings")
        if not isinstance(v, str):
            raise McpError(400, f"{key}[{k!r}] must be a string")
        out[k.strip()] = v
    return out


def _merge_secrets(value, stored: dict[str, str], key: str) -> dict[str, str]:
    """Apply a masked-map update: a ``{"len": n}`` value keeps the stored one.

    Values never leave the control plane unmasked, so an editor that shows
    lengths sends them back for unchanged entries.
    """
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise McpError(400, f"{key} must be an object of name -> value")
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip():
            raise McpError(400, f"{key} names must be non-empty strings")
        if isinstance(v, dict):
            if "len" not in v:
                raise McpError(400, f"{key}[{k!r}] must be a string or {{\"len\": n}}")
            if k in stored:
                out[k] = stored[k]
            continue
        if not isinstance(v, str):
            raise McpError(400, f"{key}[{k!r}] must be a string")
        out[k.strip()] = v
    return out


def _home_agent_flag(body: dict, transport: str, *, stored: bool = False) -> bool:
    """Whether the home agent gets this server; stdio can never be opted in."""
    wanted = bool(body["home_agent"]) if "home_agent" in body else stored
    if wanted and transport != "http":
        raise McpError(400, "the home agent can only use http MCP servers: a stdio server's "
                            "command would run on the control plane host")
    return wanted


def _checked_transport_fields(body: dict, transport: str) -> dict:
    if transport == "stdio":
        command = (body.get("command") or "").strip()
        if not command:
            raise McpError(400, "command is required for a stdio server")
        return {"command": command, "args": _str_list(body.get("args"), "args"), "url": None}
    url = (body.get("url") or "").strip()
    if not url.startswith(("https://", "http://")):
        raise McpError(400, "url must be an http(s) Streamable HTTP endpoint")
    return {"url": url, "command": None, "args": []}


class McpService:
    def __init__(self, store: Store) -> None:
        self.store = store

    # -- read ----------------------------------------------------------------

    def get(self, server_id: str) -> dict:
        server = self.store.get_mcp_server(server_id)
        if server is None:
            raise McpError(404, "MCP server not found")
        return server

    def all(self) -> list[dict]:
        return self.store.list_mcp_servers()

    def checked_names(self, names: list[str] | None) -> list[str]:
        """Validate a thread's binding against the configured servers."""
        out = list(dict.fromkeys((n or "").strip() for n in (names or []) if (n or "").strip()))
        unknown = [n for n in out if self.store.get_mcp_server_by_name(n) is None]
        if unknown:
            raise McpError(400, f"unknown MCP server(s): {', '.join(unknown)}")
        return out

    # -- write ---------------------------------------------------------------

    def create(self, body: dict) -> dict:
        name = validate_server_name(body.get("name") or "")
        transport = (body.get("transport") or "stdio").strip().lower()
        if transport not in TRANSPORTS:
            raise McpError(400, f"transport must be one of {', '.join(TRANSPORTS)}")
        fields = _checked_transport_fields(body, transport)
        try:
            return self.store.create_mcp_server(
                name=name, transport=transport, env=_str_map(body.get("env"), "env"),
                headers=_str_map(body.get("headers"), "headers"),
                enabled=bool(body.get("enabled", True)),
                home_agent=_home_agent_flag(body, transport),
                server_id="ms-" + uuid.uuid4().hex[:12], **fields,
            )
        except DuplicateMcpServerName:
            raise McpError(409, f"MCP server name {name!r} already exists") from None

    def update(self, server_id: str, body: dict) -> dict:
        """Partial update; masked env/header values keep what is stored."""
        stored = self.get(server_id)
        fields: dict = {}
        if "name" in body:
            fields["name"] = validate_server_name(body.get("name") or "")
        if "transport" in body:
            transport = (body.get("transport") or "").strip().lower()
            if transport not in TRANSPORTS:
                raise McpError(400, f"transport must be one of {', '.join(TRANSPORTS)}")
            fields["transport"] = transport
        transport = fields.get("transport", stored["transport"])
        # Switching transport must produce a complete server, not a stdio
        # entry with a URL or the other way round.
        if transport != stored["transport"]:
            fields.update(_checked_transport_fields(body, transport))
        elif transport == "http" and "url" in body:
            fields.update(_checked_transport_fields(body, transport))
        elif transport == "stdio" and ("command" in body or "args" in body):
            fields.update(_checked_transport_fields({**stored, **body}, transport))
        if "env" in body:
            fields["env"] = _merge_secrets(body["env"], stored.get("env") or {}, "env")
        if "headers" in body:
            fields["headers"] = _merge_secrets(body["headers"], stored.get("headers") or {}, "headers")
        if "enabled" in body:
            fields["enabled"] = bool(body["enabled"])
        if "home_agent" in body or "transport" in body:
            fields["home_agent"] = _home_agent_flag(body, transport,
                                                    stored=bool(stored.get("home_agent")))
        try:
            return self.store.update_mcp_server(server_id, **fields) or stored
        except DuplicateMcpServerName:
            raise McpError(409, f"MCP server name {fields.get('name')!r} already exists") from None

    def delete(self, server_id: str) -> None:
        self.get(server_id)  # 404 when missing
        self.store.delete_mcp_server(server_id)

    # -- health --------------------------------------------------------------

    async def probe(self, server_id: str) -> dict:
        """List a server's tools from the control plane and report what it finds.

        For a remote (HTTP) server this is the real health check: the control
        plane connects to the same endpoint the sandboxes will. A stdio
        server's command only exists inside a sandbox, so running it here
        would be wrong (and the control plane host is not where it runs), so
        stdio servers report the configuration the sandbox will get instead.
        """
        server = self.get(server_id)
        if server["transport"] == "stdio":
            return {
                "ok": None,
                "detail": "stdio servers run inside the sandbox: their command is not "
                          "available on the control plane, so they cannot be probed here",
                "config": server_config_toml(server),
            }
        from .mcp_client import list_remote_tools

        try:
            tools = await list_remote_tools(server["url"], server.get("headers") or {},
                                            timeout=DEFAULT_PROBE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 — any failure is a failed probe
            raise McpError(502, f"{type(exc).__name__}: {exc}") from None
        return {"ok": True, "tools": tools}


def _toml_value(value: str) -> str:
    """A TOML basic string for arbitrary user input.

    ``json.dumps`` output is a valid TOML basic string (the same trick the
    sandbox config render uses for provider fields), and JSON escapes also
    cover control characters TOML would reject inside a literal string.
    """
    return json.dumps(value)


def _toml_map(values: dict[str, str]) -> str:
    return "{ " + ", ".join(f"{_toml_value(k)} = {_toml_value(v)}" for k, v in values.items()) + " }"


def server_config_toml(server: dict) -> str:
    """The ``[servers.<name>]`` entry ankaloop reads for one server."""
    lines = [f"[servers.{server['name']}]"]
    if server["transport"] == "http":
        lines.append(f"url = {_toml_value(server['url'] or '')}")
        if server.get("headers"):
            lines.append(f"headers = {_toml_map(server['headers'])}")
    else:
        lines.append(f"command = {_toml_value(server['command'] or '')}")
        if server.get("args"):
            lines.append("args = [" + ", ".join(_toml_value(a) for a in server["args"]) + "]")
        if server.get("env"):
            lines.append(f"env = {_toml_map(server['env'])}")
    return "\n".join(lines)


def render_mcp_config_toml(servers: list[dict]) -> str:
    """The ``[servers.*]`` tables of a sandbox config.toml.

    ``[chat]`` (``mcp_tools_enabled`` / ``mcp_servers``) is not written here:
    it belongs to the ``[chat]`` table ``Config.render_sandbox_config_toml``
    writes, and TOML forbids reopening a table. Rendered only at sandbox
    creation — there is no in-place update of a running sandbox's config.
    """
    return "\n\n".join(server_config_toml(server) for server in servers) + "\n"
