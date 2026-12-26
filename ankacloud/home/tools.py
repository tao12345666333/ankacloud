"""Home agent tools (DESIGN.md §4.3): the whitelist and the thread tools.

The home agent runs on the control plane host, not in a sandbox, so its tool
registry is built from scratch here instead of using ankaloop's default
registry: a tool that is not registered cannot be offered to the model nor
executed. ankaloop's names map onto the DESIGN.md whitelist as
``read`` -> ``read_file`` and ``write``/``edit`` -> ``write_file``/``apply_patch``.

The thread and skill tools only exist in this registry; sandbox agents run
``anka serve`` with ankaloop's stock registry, which has none of them. Skills
are files (docs/SKILLS.md): ``save_skill`` writes the config dir's ``skills/``
through :class:`SkillService`, the same code path the web UI uses, so the
home agent gets validation without a shell on the host.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import threading
from collections.abc import Callable, Coroutine
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ankaloop.task import get_task_tool_schema
from ankaloop.tools import (
    BaseTool,
    MemoryTool,
    ReadFileTool,
    ToolRegistry,
    ToolResult,
    WebFetchTool,
    WebSearchTool,
)

from ..mcp import McpError, McpService
from ..memory.profile import PROFILE_ENTRIES
from ..skills import SkillService
from ..threads import ThreadService

THREAD_TOOL_NAMES = ("create_thread", "send_to_thread", "thread_status", "list_threads", "archive_thread")
SKILL_TOOL_NAMES = ("save_skill", "skill_lint", "list_skills")
MCP_TOOL_NAMES = ("list_mcp_servers",)
HOME_TOOL_NAMES = ("memory", "web_search", "web_fetch", "read_file", "task", *THREAD_TOOL_NAMES,
                   *SKILL_TOOL_NAMES, *MCP_TOOL_NAMES)
# Never available to the home agent (ankaloop's shell / write / edit tools).
FORBIDDEN_TOOL_NAMES = ("bash", "write_file", "apply_patch")
# `task` sub-agents are read-only researchers; hands-on work goes to a thread.
SUBAGENT_TOOL_NAMES = ("read_file", "web_search", "web_fetch")

# A dreamer pass holds the memory write lock for its whole read-consolidate-
# write cycle (one LLM call); a home MEMORY.md rewrite waits at most this long.
MEMORY_WRITE_LOCK_TIMEOUT = 180.0

MESSAGE_PREVIEW_CHARS = 4000


class ConfinedReadFileTool(ReadFileTool):
    """``read_file`` limited to the non-secret part of the config dir.

    The config dir also holds credentials (``github_user_token.json``,
    ``config.toml`` API keys), SQLite stores and session transcripts; with
    ``web_fetch`` in the same toolbox any readable secret is exfiltratable.
    So only an allowlist is readable: the profile entries already pushed to
    every sandbox (``PROFILE_ENTRIES``) plus ``memory/*.md``. The check runs
    on the fully resolved path, so symlinks cannot point around it.
    """

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = Path(root).expanduser().resolve()

    def readable(self, resolved: Path) -> bool:
        if not resolved.is_relative_to(self.root):
            return False
        parts = resolved.relative_to(self.root).parts
        if not parts:
            return False
        if parts[0] in PROFILE_ENTRIES:
            return True
        return parts[0] == "HEARTBEAT.md" or (
            len(parts) == 2 and parts[0] == "memory" and resolved.suffix == ".md"
        )

    def execute(self, path: str, **kwargs: Any) -> ToolResult:  # type: ignore[override]
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if not self.readable(resolved):
            allowed = ", ".join((*PROFILE_ENTRIES, "HEARTBEAT.md", "memory/*.md"))
            return ToolResult(success=False, content="",
                              error=f"read_file is limited to these config dir entries: {allowed}")
        if not resolved.exists():
            # The profile entries are optional (a fresh config dir has none of
            # them); say so instead of "File not found: <absolute host path>",
            # which reads like a broken sandbox to the agent.
            return ToolResult(success=False, content="",
                              error=f"{resolved.relative_to(self.root)} is not configured; "
                                    "the optional profile file does not exist")
        return super().execute(str(resolved), **kwargs)


def validate_public_http_url(url: str) -> None:
    """Refuse URLs that could reach services on or near the control-plane host.

    The home agent runs on the host itself, so ``web_fetch`` must never be a
    stepping stone to host-internal endpoints: only http(s) URLs whose every
    resolved address is public pass. Loopback, private, link-local (cloud
    metadata endpoints like 169.254.169.254) and reserved/multicast addresses
    are rejected, as are hostnames that cannot be resolved — unverifiable
    means unfetchable. IPv4-mapped IPv6 addresses are judged by their IPv4
    side.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"web_fetch only accepts http(s) URLs, got scheme {parts.scheme!r}")
    if not parts.hostname:
        raise ValueError("web_fetch requires an absolute URL with a hostname")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, None)}
    except socket.gaierror as exc:
        raise ValueError(f"web_fetch refused {parts.hostname!r}: hostname does not resolve ({exc})") from exc
    for raw in addresses:
        ip = ipaddress.ip_address(raw)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"web_fetch refused {url!r}: {parts.hostname} resolves to a non-public address ({ip})")


class GuardedWebFetchTool(WebFetchTool):
    """``web_fetch`` with an SSRF guard.

    The home agent is host-resident (DESIGN.md §4.3), so the registry must
    not offer an unguarded fetcher: every URL is checked with
    :func:`validate_public_http_url` before it is handed to the fetch
    backends.
    """

    def execute(self, url: str, **kwargs: Any) -> ToolResult:  # type: ignore[override]
        try:
            validate_public_http_url(url)
        except ValueError as exc:
            return ToolResult(success=False, content="", error=str(exc))
        return super().execute(url, **kwargs)


class HomeMemoryTool(MemoryTool):
    """ankaloop's ``memory`` tool pinned to the control plane's global memory.

    - Always resolves the process-wide manager (``get_memory_manager(None)``,
      the same instance the memory API and memory UI wrap) instead of the
      per-call project root, which would swap the global singleton.
    - User scope only: the home agent owns the global (config-dir) memory;
      the per-thread scopes (issue #23) are for sandbox agents.
    - MEMORY.md rewrites take the dreamer's write lock, so a rewrite never
      lands in the middle of a consolidation pass. This serializes the two
      writers but does not merge them: a rewrite based on an earlier read
      still replaces what the pass wrote (last-writer-wins).
    """

    def __init__(self, write_lock: threading.Lock | None = None) -> None:
        super().__init__()
        self.write_lock = write_lock

    def execute(self, action: str, scope: str = "user", project_root: str | None = None,  # type: ignore[override]
                **kwargs: Any) -> ToolResult:
        if scope != "user":
            return ToolResult(success=False, content="",
                              error="the home agent only uses global memory (scope='user')")
        if action != "write" or self.write_lock is None:
            return super().execute(action=action, scope=scope, **kwargs)
        if not self.write_lock.acquire(timeout=MEMORY_WRITE_LOCK_TIMEOUT):
            return ToolResult(success=False, content="",
                              error="memory consolidation is in progress; retry the write later")
        try:
            return super().execute(action=action, scope=scope, **kwargs)
        finally:
            self.write_lock.release()


class FunctionTool(BaseTool):
    """A registry tool backed by a plain function returning JSON-able data."""

    def __init__(self, name: str, description: str, parameters: dict, handler: Callable[..., Any]) -> None:
        super().__init__()
        self._name = name
        self._description = description
        self._parameters = parameters
        self._handler = handler

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    def get_parameters_schema(self) -> dict[str, Any]:
        return self._parameters

    def execute(self, **kwargs: Any) -> ToolResult:
        try:
            data = self._handler(**kwargs)
        except (LookupError, ValueError, RuntimeError) as exc:
            return ToolResult(success=False, content="", error=str(exc).strip("'\"") or type(exc).__name__)
        return ToolResult(success=True, content=json.dumps(data, ensure_ascii=False, default=str))


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


def _preview(text: str | None) -> str | None:
    if not text:
        return text
    return text if len(text) <= MESSAGE_PREVIEW_CHARS else text[:MESSAGE_PREVIEW_CHARS] + "\n… [truncated]"


class ThreadTools:
    """Handlers for the thread tools.

    Tools execute in ankaloop's sync tool worker threads, so async
    ThreadService calls are submitted back to the control plane loop through
    ``run_async``.
    """

    def __init__(self, threads: ThreadService, run_async: Callable[[Coroutine], Any],
                 on_created: Callable[[str], None] | None = None,
                 skills: SkillService | None = None,
                 mcp: McpService | None = None) -> None:
        self.threads = threads
        self.store = threads.store
        self.run_async = run_async
        self.on_created = on_created
        self.skills = skills
        self.mcp = mcp

    def _resolve(self, ref: str) -> dict:
        ref = (ref or "").strip()
        thread = self.store.get_thread(ref) if ref else None
        if thread is not None:
            return thread
        if ref:
            items, _ = self.store.list_threads(include_archived=True, limit=100_000)
            matches = [t for t in items if t["id"].startswith(ref) or t["id"].removeprefix("t-").startswith(ref)]
            if len(matches) == 1:
                return self.store.get_thread(matches[0]["id"])  # type: ignore[return-value]
            if len(matches) > 1:
                raise ValueError(f"thread id prefix {ref!r} is ambiguous: {[t['id'] for t in matches[:5]]}")
        raise LookupError(f"no thread {ref!r}; use list_threads to find ids")

    def _summary(self, thread: dict) -> dict:
        return {
            "id": thread["id"],
            "title": thread["title"],
            "origin": thread["origin"],
            "project": thread.get("project_name"),
            "repo_url": thread.get("repo_url"),
            "branch": thread.get("branch"),
            "skills": thread.get("skills") or [],
            "sandbox_state": thread["sandbox_state"],
            "agent_state": thread["agent_state"],
            "created_at": _iso(thread["created_at"]),
            "last_active_at": _iso(thread["last_active_at"]),
            "archived_at": _iso(thread["archived_at"]),
        }

    def create_thread(self, title: str, prompt: str, template: str | None = None,
                      repo: str | None = None, skills: list[str] | None = None,
                      mcp_servers: list[str] | None = None,
                      notify_on_complete: bool = False) -> dict:
        if not (prompt or "").strip():
            raise ValueError("prompt is required: the first message the thread agent receives")
        bound = self._checked_skills(skills)
        bound_mcp = self._checked_mcp(mcp_servers)
        project_id = repo_url = None
        if repo:
            repo = repo.strip()
            project = self.store.get_project_by_name(repo) or next(
                (p for p in self.store.list_projects() if p["repo_url"].rstrip("/") == repo.rstrip("/")), None
            )
            if project is not None:
                project_id = project["id"]
            elif repo.startswith(("https://", "http://")):
                repo_url = repo
            else:
                names = [p["name"] for p in self.store.list_projects()]
                raise LookupError(f"unknown project {repo!r}; known projects: {names}, or pass a repo URL")
        thread = self.threads.create_thread(
            title=(title or "").strip() or "New thread", origin="home",
            template=template or None, repo_url=repo_url, project_id=project_id,
            skills=bound, mcp_servers=bound_mcp,
            notify_on_complete=bool(notify_on_complete),
        )
        self.run_async(self.threads.send(thread["id"], prompt))
        if self.on_created is not None:
            self.on_created(thread["id"])
        return {"created": self._summary(self.store.get_thread(thread["id"]) or thread),
                "note": "The thread is running in its own sandbox; you get a [system] message when it finishes."}

    def _checked_skills(self, skills: list[str] | None) -> list[str]:
        names = list(dict.fromkeys(n.strip() for n in (skills or []) if (n or "").strip()))
        if names and self.skills is not None:
            unknown = [n for n in names if n not in self.skills.names()]
            if unknown:
                raise LookupError(f"unknown skill(s) {unknown}; available: {sorted(self.skills.names())}")
        return names

    def _checked_mcp(self, servers: list[str] | None) -> list[str]:
        names = list(dict.fromkeys(n.strip() for n in (servers or []) if (n or "").strip()))
        if names and self.mcp is not None:
            try:
                return self.mcp.checked_names(names)
            except McpError as exc:
                raise ValueError(exc.detail) from None
        return names

    def list_mcp_servers(self) -> dict:
        """MCP servers configured on the control plane (no secret values)."""
        if self.mcp is None:
            return {"servers": []}
        return {"servers": [
            {"name": s["name"], "transport": s["transport"], "enabled": s["enabled"],
             "home_agent": s["home_agent"],
             "target": s["url"] if s["transport"] == "http" else s["command"],
             "env": sorted((s.get("env") or {})), "headers": sorted((s.get("headers") or {}))}
            for s in self.mcp.all()
        ]}

    def send_to_thread(self, thread_id: str, message: str) -> dict:
        thread = self._resolve(thread_id)
        if not (message or "").strip():
            raise ValueError("message is required")
        self.run_async(self.threads.send(thread["id"], message))
        return {"sent": True, "thread": self._summary(self.store.get_thread(thread["id"]) or thread)}

    def thread_status(self, thread_id: str) -> dict:
        thread = self._resolve(thread_id)
        tid = thread["id"]
        status = self._summary(thread)
        for key, etype in (("last_user_message", "user.message"),
                           ("last_assistant_message", "assistant.message"),
                           ("last_error", "turn.error")):
            event = self.store.latest_event(tid, etype)
            if event is not None:
                payload = event["payload"]
                status[key] = {"at": _iso(event["created_at"]),
                               "content": _preview(payload.get("content") or payload.get("error"))}
        return status

    def list_threads(self, include_archived: bool = False, limit: int = 20) -> dict:
        items, total = self.store.list_threads(include_archived=bool(include_archived),
                                               limit=max(1, min(int(limit), 100)))
        return {"threads": [self._summary(t) for t in items], "total": total}

    def archive_thread(self, thread_id: str) -> dict:
        thread = self._resolve(thread_id)
        self.run_async(self.threads.archive(thread["id"]))
        return {"archived": thread["id"]}

    def tools(self) -> list[BaseTool]:
        thread_id = {"type": "string", "description": "Thread id (t-…) or a unique prefix of it"}
        return [
            FunctionTool(
                "create_thread",
                "Start a new thread: an agent in its own cloud sandbox (shell, files, git) that "
                "works on `prompt`. Use it for anything hands-on — code, repos, commands, long "
                "tasks. The prompt must be self-contained; the thread agent does not see this chat.",
                _schema({
                    "title": {"type": "string", "description": "Short thread title"},
                    "prompt": {"type": "string", "description": "Complete task description for the thread agent"},
                    "template": {"type": "string", "description": "Optional sandbox template override"},
                    "repo": {"type": "string",
                             "description": "Optional project name (preferred) or https repo URL to clone"},
                    "skills": {"type": "array", "items": {"type": "string"},
                               "description": "Optional skill names bound to the thread: every turn "
                                              "of it is told to use them (docs/SKILLS.md)"},
                    "mcp_servers": {"type": "array", "items": {"type": "string"},
                                    "description": "Optional MCP server names (see list_mcp_servers) "
                                                   "the thread's sandbox connects to. Omit for every "
                                                   "enabled server."},
                    "notify_on_complete": {"type": "boolean",
                                           "description": "Push a Telegram notice when the thread's "
                                                          "turns finish. Set it when the user asked "
                                                          "to be told when the work is done."},
                }, ["title", "prompt"]),
                self.create_thread,
            ),
            FunctionTool(
                "send_to_thread",
                "Send a follow-up message to an existing thread's agent (fails if it is busy or archived).",
                _schema({"thread_id": thread_id, "message": {"type": "string"}}, ["thread_id", "message"]),
                self.send_to_thread,
            ),
            FunctionTool(
                "thread_status",
                "Sandbox/agent state of a thread plus its latest user message, final assistant "
                "reply (its conclusion) and latest error.",
                _schema({"thread_id": thread_id}, ["thread_id"]),
                self.thread_status,
            ),
            FunctionTool(
                "list_threads",
                "List threads, most recently active first.",
                _schema({"include_archived": {"type": "boolean"},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, []),
                self.list_threads,
            ),
            FunctionTool(
                "archive_thread",
                "Archive a thread: destroys its sandbox (events are kept) and folds its "
                "conclusions into memory.",
                _schema({"thread_id": thread_id}, ["thread_id"]),
                self.archive_thread,
            ),
            FunctionTool(
                "list_mcp_servers",
                "MCP servers configured on the control plane: whether each is enabled, and whether "
                "it is offered to you (home_agent) as home_mcp__<server>__<tool> tools. Secret values "
                "are never shown; only the names of env vars / headers are.",
                _schema({}, []),
                self.list_mcp_servers,
            ),
        ]


class SkillTools:
    """Handlers for the skill tools (docs/SKILLS.md §4).

    They are thin wrappers over :class:`SkillService`, so the home agent and
    the web UI create skills through exactly the same validation and the same
    atomic write. Skill content is model output: names, paths and size limits
    are checked by the service, never by the tool.

    The model-facing argument is ``skill_name``, not ``name``: ankaloop's
    ``ToolRegistry.execute_tool(name, **kwargs)`` forwards the tool's own name
    as a keyword, so a ``name`` argument would always collide with it.
    """

    def __init__(self, skills: SkillService) -> None:
        self.skills = skills

    def save_skill(self, skill_name: str, files: dict[str, str], overwrite: bool = False) -> dict:
        skill = self.skills.save(skill_name, files, overwrite=bool(overwrite))
        return {
            "saved": True,
            "name": skill["name"],
            "description": skill["description"],
            "files": skill["files"],
            "note": "Pushed into every sandbox created from now on. Bind it to a thread "
                    "with create_thread(skills=[...]) so its turns use it.",
            "skills": [s["name"] for s in self.skills.list()],
        }

    def skill_lint(self, skill_name: str) -> dict:
        skill = self.skills.get(skill_name)
        error = skill.get("error")
        return {"ok": not error, "errors": [error] if error else [], "skill": skill}

    def list_skills(self) -> dict:
        return {"skills": self.skills.list()}

    def tools(self) -> list[BaseTool]:
        name_schema = {"type": "string",
                       "description": "Skill name: lowercase letters, digits, single hyphens "
                                      "(e.g. release-notes)"}
        return [
            FunctionTool(
                "save_skill",
                "Create or replace a skill in the ankaloop config dir (skills/<skill_name>/). The "
                "skill is a file set a thread mounts; binding it is what puts it in a sandbox. `files` maps "
                "relative paths to file contents and MUST include SKILL.md with YAML frontmatter "
                "(name, description, optional auto_trigger / parameters). Structure and wording "
                "guidance: the built-in skill-creator skill. Invalid content is rejected with the "
                "exact errors; fix them and call again.",
                _schema({
                    "skill_name": name_schema,
                    "files": {"type": "object", "additionalProperties": {"type": "string"},
                              "description": "Map of relative path to file content. Must include "
                                             "SKILL.md, e.g. {\"SKILL.md\": \"---\\nname: x\\n---\\n…\"}"},
                    "overwrite": {"type": "boolean",
                                  "description": "Replace an existing skill of the same name (default false)"},
                }, ["skill_name", "files"]),
                self.save_skill,
            ),
            FunctionTool(
                "skill_lint",
                "Validate a skill in the config dir (frontmatter, name rules, file layout) without "
                "changing it.",
                _schema({"skill_name": name_schema}, ["skill_name"]),
                self.skill_lint,
            ),
            FunctionTool(
                "list_skills",
                "List the skills in the config dir with their descriptions and files.",
                _schema({}, []),
                self.list_skills,
            ),
        ]


def build_home_tool_registry(config_dir: Path, thread_tools: ThreadTools,
                             memory_write_lock: threading.Lock | None = None,
                             skill_tools: SkillTools | None = None) -> ToolRegistry:
    """The home agent's whole tool surface — nothing else is registered."""
    registry = ToolRegistry()
    registry.register(HomeMemoryTool(memory_write_lock))
    registry.register(WebSearchTool())
    registry.register(GuardedWebFetchTool())
    registry.register(ConfinedReadFileTool(config_dir))
    task_spec = get_task_tool_schema()
    task_spec["function"] = {
        **task_spec["function"],
        "description": task_spec["function"]["description"]
        + "\nIn the home agent every sub-agent is a read-only researcher (read_file within the "
          "config dir, web_search, web_fetch) whatever agent_type says; dispatch hands-on work "
          "with create_thread instead.",
    }
    registry.register_spec(task_spec)
    for tool in thread_tools.tools():
        registry.register(tool)
    if skill_tools is not None:
        for tool in skill_tools.tools():
            registry.register(tool)
    return registry
