"""Web channel: threads API, event history, SSE stream, sandbox file access,
GitHub status, and the /portal/ reverse proxy into sandbox ports (§9.2)."""

import asyncio
import logging
import pathlib
from typing import TYPE_CHECKING, Awaitable, Callable

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from ..attachments import AttachmentError, decode_images
from ..github.apps import GitHubReposUnavailable, import_projects
from ..mcp import McpError, McpService, mask_mcp_server
from ..memory.probe import check_memory_callback
from ..projects import ProjectError, ProjectService, mask_env
from ..providers import ProviderError, ProviderService, mask_provider
from ..runner import SteerUnavailable, SteerUnsupported
from ..sandbox.providers import (
    SandboxProviderError,
    SandboxProviderService,
    mask_sandbox_provider,
)
from ..sandbox.catalog import catalog
from ..sandbox.settings import SandboxSettings
from ..settings import SettingsError, SettingsService
from ..skills import SkillError, SkillService
from ..threads import NotSteerable, ThreadService

if TYPE_CHECKING:
    from ..channels.notify import CompletionNotifier
    from ..channels.telegram import TelegramChannel
    from ..github.apps import AppRepos
    from ..home.agent import HomeAgentService

logger = logging.getLogger(__name__)

HOME_ID = "home"  # the Home session (home agent); thread ids are "t-…"

STATIC_DIR = pathlib.Path(__file__).parent / "static"

HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})

PORTAL_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]


def _provider_routes(router: APIRouter, providers: ProviderService) -> None:
    """Provider CRUD + model probing.

    Registered only when a store-backed ``ProviderService`` is passed, so the
    routes never exist without something to serve them.
    """

    def call(fn, *args) -> dict:
        try:
            return mask_provider(fn(*args))
        except ProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    async def probe(body: dict | None, provider_id: str | None = None) -> dict:
        try:
            return await providers.probe_models(body or {}, provider_id)
        except ProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.get("/api/providers")
    async def list_providers() -> dict:
        return {"providers": [mask_provider(p) for p in providers.list()]}

    @router.post("/api/providers")
    async def create_provider(body: dict) -> dict:
        return call(providers.create, body or {})

    # Probe an unsaved provider (add form: api_type + base_url + api_key).
    @router.post("/api/providers/probe-models")
    async def probe_models(body: dict | None = None) -> dict:
        return await probe(body)

    @router.get("/api/providers/{provider_id}")
    async def get_provider(provider_id: str) -> dict:
        return call(providers.get, provider_id)

    @router.put("/api/providers/{provider_id}")
    async def update_provider(provider_id: str, body: dict) -> dict:
        return call(providers.update, provider_id, body or {})

    @router.delete("/api/providers/{provider_id}")
    async def delete_provider(provider_id: str) -> dict:
        try:
            providers.delete(provider_id)
        except ProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        return {"ok": True}

    @router.post("/api/providers/{provider_id}/probe-models")
    async def probe_provider_models(provider_id: str, body: dict | None = None) -> dict:
        return await probe(body, provider_id)


def _sandbox_provider_routes(router: APIRouter, providers: SandboxProviderService,
                             settings: SandboxSettings) -> None:
    """Sandbox runtime CRUD, the capability catalog, and the shared settings."""

    def call(fn, *args) -> dict:
        try:
            return mask_sandbox_provider(fn(*args))
        except SandboxProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.get("/api/sandbox-providers/catalog")
    async def sandbox_provider_catalog() -> dict:
        return {"kinds": catalog()}

    @router.get("/api/sandbox-providers")
    async def list_sandbox_providers() -> dict:
        return {"providers": [mask_sandbox_provider(p) for p in providers.list()]}

    @router.post("/api/sandbox-providers")
    async def create_sandbox_provider(body: dict | None = None) -> dict:
        return call(providers.create, body or {})

    # Check an unsaved provider's key (add form) or a stored one.
    @router.post("/api/sandbox-providers/ping")
    async def ping_unsaved(body: dict | None = None) -> dict:
        try:
            return await providers.ping(body or {})
        except SandboxProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.get("/api/sandbox-providers/{provider_id}")
    async def get_sandbox_provider(provider_id: str) -> dict:
        return call(providers.get, provider_id)

    @router.put("/api/sandbox-providers/{provider_id}")
    async def update_sandbox_provider(provider_id: str, body: dict) -> dict:
        return call(providers.update, provider_id, body)

    @router.delete("/api/sandbox-providers/{provider_id}")
    async def delete_sandbox_provider(provider_id: str) -> dict:
        try:
            providers.delete(provider_id)
        except SandboxProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        return {"ok": True}

    @router.post("/api/sandbox-providers/{provider_id}/ping")
    async def ping_sandbox_provider(provider_id: str, body: dict | None = None) -> dict:
        try:
            return await providers.ping(body or {}, provider_id)
        except SandboxProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    # The templates an account can start from (E2B only), with the machine
    # size each was built with: the provider form offers them as a picker.
    @router.post("/api/sandbox-providers/templates")
    async def list_sandbox_templates(body: dict | None = None) -> dict:
        body = body or {}
        try:
            return {"templates": await providers.templates(body, body.get("provider_id"))}
        except SandboxProviderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    # A template's built-in size, for the read-only hint beside the picker.
    @router.get("/api/sandbox-providers/{provider_id}/template-size")
    async def sandbox_template_size(provider_id: str, name: str = "") -> dict:
        size = await providers.template_size(provider_id, name)
        return {"template": name, "size": size}

    @router.get("/api/settings/sandbox")
    async def get_sandbox_settings() -> dict:
        return settings.as_dict()

    @router.put("/api/settings/sandbox")
    async def save_sandbox_settings(body: dict | None = None) -> dict:
        try:
            return settings.save(body or {})
        except SettingsError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None


def _mcp_routes(router: APIRouter, mcp: McpService) -> None:
    """MCP server CRUD + health, always with env/header values masked."""

    def call(fn, *args) -> dict:
        try:
            return mask_mcp_server(fn(*args))
        except McpError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.get("/api/mcp/servers")
    async def list_mcp_servers() -> dict:
        return {"servers": [mask_mcp_server(s) for s in mcp.all()]}

    @router.post("/api/mcp/servers")
    async def create_mcp_server(body: dict) -> dict:
        return call(mcp.create, body or {})

    @router.get("/api/mcp/servers/{server_id}")
    async def get_mcp_server(server_id: str) -> dict:
        return call(mcp.get, server_id)

    @router.put("/api/mcp/servers/{server_id}")
    async def update_mcp_server(server_id: str, body: dict) -> dict:
        return call(mcp.update, server_id, body or {})

    @router.delete("/api/mcp/servers/{server_id}")
    async def delete_mcp_server(server_id: str) -> dict:
        try:
            mcp.delete(server_id)
        except McpError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        return {"ok": True}

    @router.post("/api/mcp/servers/{server_id}/probe")
    async def probe_mcp_server(server_id: str) -> dict:
        try:
            return await mcp.probe(server_id)
        except McpError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None


def _settings_routes(router: APIRouter, settings: SettingsService,
                     telegram: "TelegramChannel | None",
                     notifier: "CompletionNotifier | None" = None) -> None:
    """Settings the Web UI owns (stored in SQLite, env as the fallback)."""

    def status() -> dict:
        if telegram is None:
            return {"enabled": False, "running": False, "username": None,
                    "allowed_user_ids": [], "last_message_at": None}
        return telegram.status()

    @router.get("/api/settings/telegram")
    async def get_telegram_settings() -> dict:
        return {**settings.telegram(), "status": status()}

    @router.put("/api/settings/telegram")
    async def save_telegram_settings(body: dict | None = None) -> dict:
        try:
            saved = settings.save_telegram(body or {})
        except SettingsError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        if telegram is not None:
            await telegram.reload()
        return {**saved, "status": status()}

    @router.get("/api/settings/memory")
    async def get_memory_settings() -> dict:
        return settings.memory()

    @router.put("/api/settings/memory")
    async def save_memory_settings(body: dict | None = None) -> dict:
        try:
            return settings.save_memory(body or {})
        except SettingsError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.post("/api/settings/memory/check")
    async def check_memory_callback_settings(body: dict | None = None) -> dict:
        """Probe the memory callback (health + auth) without secrets.

        Optional unsaved form values (``public_url``, ``memory_public_url`` and
        ``token``) are accepted like the Telegram/Notifications checks; an
        absent field falls back to the stored setting.
        """
        body = body or {}
        public = body.get("public_url")
        if not isinstance(public, str):
            public = settings.public_url()
        memory = body.get("memory_public_url")
        if not isinstance(memory, str):
            memory = settings.memory_public_url()
        token = body.get("token")
        has_token = bool(settings.memory_token()) or (
            isinstance(token, str) and bool(token.strip()))
        url = memory.strip().rstrip("/") or public.strip().rstrip("/")
        return await check_memory_callback(url, has_token=has_token)

    @router.post("/api/settings/telegram/check")
    async def check_telegram_token(body: dict | None = None) -> dict:
        """getMe against the given (unsaved) token, or the configured one."""
        if telegram is None:
            return {"ok": False, "error": "the Telegram channel is not available"}
        token = (body or {}).get("bot_token")
        if isinstance(token, dict):  # masked: check what is configured
            token = None
        return await telegram.check(token if isinstance(token, str) and token.strip() else None)

    @router.get("/api/settings/notifications")
    async def get_notification_settings() -> dict:
        return settings.notifications()

    @router.put("/api/settings/notifications")
    async def save_notification_settings(body: dict | None = None) -> dict:
        try:
            return settings.save_notifications(body or {})
        except SettingsError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.post("/api/settings/notifications/check")
    async def check_notification_token(body: dict | None = None) -> dict:
        """getMe against the given (unsaved) notify token, or the configured one."""
        if notifier is None:
            return {"ok": False, "error": "the notifier is not available"}
        token = (body or {}).get("bot_token")
        if isinstance(token, dict):  # masked: check what is configured
            token = None
        return await notifier.check(token if isinstance(token, str) and token.strip() else None)


def create_web_router(threads: ThreadService, projects: ProjectService, *,
                      skills: SkillService | None = None,
                      providers: ProviderService | None = None,
                      mcp: McpService | None = None,
                      home: "HomeAgentService | None" = None,
                      app_repos: "Callable[[], Awaitable[AppRepos]] | None" = None,
                      http_client: httpx.AsyncClient | None = None,
                      settings: SettingsService | None = None,
                      telegram: "TelegramChannel | None" = None,
                      notifier: "CompletionNotifier | None" = None,
                      sandbox_providers: SandboxProviderService | None = None,
                      sandbox_settings: SandboxSettings | None = None) -> APIRouter:
    router = APIRouter(tags=["web"])
    if sandbox_providers is not None and sandbox_settings is not None:
        _sandbox_provider_routes(router, sandbox_providers, sandbox_settings)
    if http_client is None:
        # Unbounded read timeout: sandbox apps may stream (SSE) through the
        # portal; connect/write/pool stay bounded.
        http_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))

    def _thread_or_404(thread_id: str) -> dict:
        thread = threads.get_thread(thread_id)
        if thread is None:
            raise HTTPException(status_code=404, detail="thread not found")
        return thread

    def _session_or_404(thread_id: str) -> dict:
        """A thread, or the Home session (served by the home agent, no sandbox)."""
        if home is not None and thread_id == HOME_ID:
            return _public_thread(home.as_thread())
        return _thread_or_404(thread_id)

    def _binding_mode() -> dict:
        """How unbound threads behave right now (docs/SKILLS.md §5.6).

        The Web picker needs the same rule the runner applies, or it would
        offer a choice that is already the default.
        """
        available = skills.usable_names() if skills is not None else []
        limit = threads.config.skills_default_bind_max
        return {
            "available": available,
            "default_bind": bool(limit > 0 and len(available) <= limit),
            "default_bind_max": limit,
        }

    def _checked_skills(value) -> list[str]:
        """Validate a thread's skill binding against the control plane's skills.

        A binding is only a promise about the prompt prefix, but a typo would
        be silently useless, so unknown names are rejected here rather than
        filtered later.
        """
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise HTTPException(status_code=400, detail="skills must be a list of skill names")
        names = list(dict.fromkeys(v.strip() for v in value if v.strip()))
        if skills is None:
            return names
        known = skills.names()
        unknown = [n for n in names if n not in known]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"unknown skill(s): {', '.join(unknown)}")
        return names

    def _checked_mcp(value) -> list[str]:
        """Validate a thread's MCP binding; unknown servers are a 400, not a no-op."""
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise HTTPException(status_code=400, detail="mcp_servers must be a list of server names")
        if mcp is None:
            return []
        try:
            return mcp.checked_names(value)
        except McpError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    # Client-facing thread shape: never expose the session backup blob or the
    # sandbox/GitHub secret references (§4.2); internal callers use the store
    # directly and keep them.
    PUBLIC_THREAD_STRIPPED = frozenset({"session_backup", "github_secret", "sandbox_api_key"})

    _sp_name_cache: dict[str, str] = {}

    def _provider_name(provider_id) -> str:
        if not provider_id:
            return ""
        name = _sp_name_cache.get(provider_id)
        if name is None and sandbox_providers is not None:
            row = sandbox_providers.get(provider_id)
            name = (row or {}).get("name") or ""
            _sp_name_cache[provider_id] = name
        return name or ""

    def _public_thread(thread: dict) -> dict:
        out = {k: v for k, v in thread.items() if k not in PUBLIC_THREAD_STRIPPED}
        pid = thread.get("sandbox_provider_id")
        out["sandbox_provider_name"] = _provider_name(pid) if pid else ""
        # The thread's own model choice, named for display; empty when it
        # follows the resolved default provider.
        llm_mid = thread.get("llm_model_id")
        out["llm_provider_name"] = ""
        out["llm_model"] = ""
        if llm_mid and providers is not None:
            found = providers.store.get_provider_model(llm_mid)
            if found is not None:
                out["llm_provider_name"] = found[0]["name"]
                out["llm_model"] = found[1]["model"]
        # The sidebar tints each thread with its project's color, so every
        # thread shape carries it next to the project name.
        project = projects.store.get_project(thread["project_id"]) if thread.get("project_id") else None
        out["project_color"] = (project or {}).get("color") or ""
        return out

    @router.get("/api/threads")
    async def list_threads(include_archived: bool = False, limit: int = 100, offset: int = 0) -> dict:
        items, total = threads.list_threads(
            include_archived=include_archived, limit=max(1, limit), offset=max(0, offset)
        )
        return {"threads": [_public_thread(t) for t in items], "total": total,
                "has_more": offset + len(items) < total}

    @router.get("/api/board")
    async def board() -> dict:
        """Every unarchived thread plus the Home session, each with its board column."""
        home_thread = home.as_thread() if home is not None else None
        return threads.board(home=home_thread)

    @router.post("/api/threads")
    async def create_thread(body: dict | None = None) -> dict:
        body = body or {}
        project_id = body.get("project_id") or None
        notify = bool(body.get("notify_on_complete"))
        if notify and settings is not None and not settings.notifications()["enabled"]:
            # Accepting the flag without a way to send would be a silent no-op.
            raise HTTPException(status_code=400,
                                detail="notifications are not configured (Settings → Notifications)")
        if project_id:
            try:
                projects.get(project_id)
            except ProjectError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        try:
            thread = threads.create_thread(
                title=body.get("title") or "New thread",
                origin="web",
                template=body.get("template"),
                repo_url=body.get("repo_url"),
                project_id=project_id,
                skills=_checked_skills(body.get("skills")),
                mcp_servers=_checked_mcp(body.get("mcp_servers")),
                notify_on_complete=notify,
                model_id=body.get("model_id"),
                effort=body.get("effort"),
            )
        except ValueError as exc:
            # Bad model / effort selection.
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return _public_thread(thread)

    @router.get("/api/threads/{thread_id}")
    async def get_thread(thread_id: str) -> dict:
        return _public_thread(_session_or_404(thread_id))

    @router.post("/api/threads/{thread_id}/messages")
    async def send_message(thread_id: str, body: dict) -> dict:
        _session_or_404(thread_id)
        body = body or {}
        content = str(body.get("content") or "").strip()
        try:
            images = decode_images(body.get("images"))
        except AttachmentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if not content and not images:
            raise HTTPException(status_code=400, detail="content or images is required")
        if home is not None and thread_id == HOME_ID:
            return await home.send(content, images=images)
        try:
            return await threads.send(thread_id, content, images=images)
        except (RuntimeError, ValueError) as exc:
            # RuntimeError: busy turn; ValueError: archived thread
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/api/attachments/{attachment_id}")
    async def get_attachment(attachment_id: str):
        """Serve an image attachment stored with a message (replay + preview)."""
        attachment = threads.store.get_attachment(attachment_id)
        if attachment is None:
            raise HTTPException(status_code=404, detail="attachment not found")
        return Response(
            content=attachment["data"],
            media_type=attachment["mime"],
            headers={"Cache-Control": "private, max-age=31536000, immutable"},
        )

    @router.post("/api/threads/{thread_id}/steer")
    async def steer_thread(thread_id: str, body: dict) -> dict:
        """Add an instruction to the thread's running turn (no new turn)."""
        _session_or_404(thread_id)
        content = (body or {}).get("content", "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        if home is not None and thread_id == HOME_ID:
            try:
                return await home.steer(content)
            except NotSteerable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            return await threads.steer(thread_id, content)
        except NotSteerable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SteerUnsupported as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except SteerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/threads/{thread_id}/cancel")
    async def cancel(thread_id: str, body: dict | None = None) -> dict:
        _session_or_404(thread_id)
        if home is not None and thread_id == HOME_ID:
            await home.cancel()
            return {"ok": True}
        await threads.cancel(thread_id, force=bool((body or {}).get("force")))
        return {"ok": True}

    @router.post("/api/threads/{thread_id}/reset")
    async def reset_session(thread_id: str) -> dict:
        """New session for the home agent: cancel its turns, clear context."""
        if home is None or thread_id != HOME_ID:
            raise HTTPException(status_code=404, detail="only the home session supports reset")
        await home.reset_session()
        return {"ok": True}

    @router.patch("/api/threads/{thread_id}")
    async def update_thread(thread_id: str, body: dict) -> dict:
        """Thread settings a client may change after creation (skills, MCP servers)."""
        _thread_or_404(thread_id)
        body = body or {}
        if "skills" in body:
            threads.set_skills(thread_id, _checked_skills(body["skills"]))
        if "mcp_servers" in body:
            threads.set_mcp_servers(thread_id, _checked_mcp(body["mcp_servers"]))
        return _public_thread(threads.get_thread(thread_id))

    @router.post("/api/threads/{thread_id}/rename")
    async def rename_thread(thread_id: str, body: dict) -> dict:
        _thread_or_404(thread_id)
        title = (body or {}).get("title", "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="title is required")
        threads.rename_thread(thread_id, title)
        return {"ok": True}

    @router.post("/api/threads/{thread_id}/archive")
    async def archive(thread_id: str) -> dict:
        _thread_or_404(thread_id)
        await threads.archive(thread_id)
        return {"ok": True}

    # -- skills ------------------------------------------------------------
    # Skills live as files in the config dir (docs/SKILLS.md): the routes read
    # and write that directory, and the next sandbox push carries the result.

    if skills is not None:
        def _skill_call(fn, *args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except SkillError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None

        @router.get("/api/skills")
        async def list_skills() -> dict:
            listed = await asyncio.to_thread(skills.list)
            return {"skills": listed, "binding": _binding_mode()}

        @router.get("/api/skills/{name}")
        async def get_skill(name: str) -> dict:
            return await asyncio.to_thread(_skill_call, skills.get, name)

        @router.get("/api/skills/{name}/body")
        async def get_skill_body(name: str) -> dict:
            return {"name": name,
                    "body": await asyncio.to_thread(_skill_call, skills.body, name)}

        @router.put("/api/skills/{name}")
        async def put_skill(name: str, body: dict) -> dict:
            body = body or {}
            return await asyncio.to_thread(
                _skill_call, skills.save, name, body.get("files") or {},
                overwrite=bool(body.get("overwrite")),
            )

        @router.delete("/api/skills/{name}")
        async def delete_skill(name: str) -> dict:
            await asyncio.to_thread(_skill_call, skills.delete, name)
            return {"ok": True}

    # -- projects ----------------------------------------------------------

    def _project_call(fn, *args):
        try:
            return mask_env(fn(*args))
        except ProjectError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @router.get("/api/projects")
    async def list_projects() -> dict:
        return {"projects": [mask_env(p) for p in projects.list()]}

    @router.post("/api/projects")
    async def create_project(body: dict) -> dict:
        return _project_call(projects.create, body or {})

    @router.get("/api/projects/{project_id}")
    async def get_project(project_id: str) -> dict:
        return _project_call(projects.get, project_id)

    @router.put("/api/projects/{project_id}")
    async def update_project(project_id: str, body: dict) -> dict:
        return _project_call(projects.update, project_id, body or {})

    @router.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str) -> dict:
        _project_call(projects.get, project_id)  # 404 when missing
        try:
            projects.delete(project_id)
        except ProjectError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None
        return {"ok": True}

    # -- providers ---------------------------------------------------------

    if providers is not None:
        _provider_routes(router, providers)

    # -- MCP servers -------------------------------------------------------
    # Servers are rows here and rendered into each sandbox's config.toml (see
    # mcp.py); nothing about them is stored in a sandbox.

    if mcp is not None:
        _mcp_routes(router, mcp)

    if settings is not None:
        _settings_routes(router, settings, telegram, notifier)

    @router.get("/api/threads/{thread_id}/events")
    async def events(thread_id: str, after_seq: int = 0, limit: int = 1000,
                     types: str | None = None) -> dict:
        """Event history; ``types`` (comma-separated) narrows it to those types."""
        _session_or_404(thread_id)
        only = [t for t in (types or "").split(",") if t] or None
        return {"events": threads.store.get_events(thread_id, after_seq=after_seq,
                                                   limit=limit, types=only)}

    @router.get("/api/threads/{thread_id}/stream")
    async def stream(thread_id: str, request: Request, after_seq: int = 0, types: str | None = None):
        _session_or_404(thread_id)
        # Reconnect support: EventSource sends Last-Event-ID on auto-retry.
        try:
            last_id = int(request.headers.get("last-event-id", ""))
            after_seq = max(after_seq, last_id)
        except ValueError:
            pass
        only = [t for t in (types or "").split(",") if t] or None

        async def gen():
            queue = await threads.bus.subscribe(thread_id)
            try:
                # A coalesced span still open in memory would be missing from
                # the backlog below, and its later fragments arrive with seqs
                # this client has already passed: write it before replaying.
                await threads.bus.flush(thread_id)
                last_seq = after_seq
                # replay backlog first, then live events; page through it
                # because get_events caps each request at `limit` events and
                # long turns produce thousands of tool/chunk events. With
                # `types`, rows the client filtered out are simply skipped.
                backlog_after = after_seq
                while True:
                    batch = threads.store.get_events(
                        thread_id, after_seq=backlog_after, limit=1000, types=only
                    )
                    for event in batch:
                        last_seq = event["seq"]
                        yield f"id: {event['seq']}\ndata: {threads.bus.encode(event)}\n\n"
                    if len(batch) < 1000:
                        break
                    backlog_after = batch[-1]["seq"]
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if event["seq"] <= last_seq:
                        continue
                    last_seq = event["seq"]
                    yield f"id: {event['seq']}\ndata: {threads.bus.encode(event)}\n\n"
            finally:
                await threads.bus.unsubscribe(thread_id, queue)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @router.get("/api/threads/{thread_id}/files/{path:path}")
    async def read_file(thread_id: str, path: str):
        from ..runner import session_cwd

        thread = _thread_or_404(thread_id)
        if path.startswith("/") or ".." in path.split("/"):
            raise HTTPException(status_code=400, detail="invalid path")
        if not thread.get("sandbox_id") or thread.get("sandbox_state") != "running":
            raise HTTPException(status_code=409, detail="sandbox not running")
        try:
            provider = threads.runner.provider_for(thread)
            sandbox = await provider.connect(thread["sandbox_id"], timeout=60)
        except Exception as exc:
            raise HTTPException(status_code=502, detail="sandbox not reachable") from exc
        try:
            content = await sandbox.files_read(f"{session_cwd(thread)}/{path}")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="file not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="sandbox file read failed") from exc
        return {"path": path, "content": content}

    @router.get("/api/github/status")
    async def github_status() -> dict:
        creds = threads.runner.credentials
        if creds is None or not hasattr(creds, "status"):
            return {"mode": "none"}
        return creds.status()

    # -- GitHub repos -> projects (§4.3): the user token only reaches repos
    # granted to the App installation, so granting happens on GitHub and this
    # only lists what is reachable + turns it into projects.
    if app_repos is not None:

        @router.get("/api/github/repos")
        async def github_repos() -> dict:
            try:
                found = await app_repos()
            except GitHubReposUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            # repo_url -> project id, so the UI shows which repos are already
            # projects instead of offering to import them twice
            project_ids = {p["repo_url"].lower(): p["id"] for p in projects.list()}
            repos = [{**r, "project_id": project_ids.get(r["repo_url"].lower())}
                     for r in found.repos]
            return {
                "repos": sorted(repos, key=lambda r: r["full_name"].lower()),
                "installations": [vars(i) for i in found.installations],
                **found.links(),
            }

        @router.post("/api/github/import-repos")
        async def github_import_repos(body: dict | None = None) -> dict:
            names = [str(n) for n in ((body or {}).get("repos") or [])]
            if not names:
                raise HTTPException(status_code=400, detail="repos is required")
            try:
                found = await app_repos()
            except GitHubReposUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            try:
                result = import_projects(projects, names, found.repos)
            except ProjectError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
            return {**result, "created": [mask_env(p) for p in result["created"]]}

    # -- /portal/ reverse proxy (§9.2): expose a sandbox port through the
    # control plane so the user can open a dev server started by an agent.
    # Streaming both ways; only the Location header is rewritten — enough for
    # self-hosted apps that redirect with absolute or root-relative URLs.
    _portal_urls: dict[tuple[str, int], str] = {}

    async def _proxy(thread_id: str, port: int, path: str, request: Request):
        thread = threads.get_thread(thread_id)
        if thread is None:
            raise HTTPException(status_code=404, detail="thread not found")
        if not thread.get("sandbox_id") or thread.get("sandbox_state") not in ("running", "paused"):
            raise HTTPException(status_code=409, detail="sandbox not running")
        if not 1 <= port <= 65535:
            raise HTTPException(status_code=400, detail="invalid port")
        try:
            provider = threads.runner.provider_for(thread)
            if not provider.supports("ports"):
                raise HTTPException(status_code=501, detail="this sandbox provider cannot expose ports")
            sandbox = await provider.connect(thread["sandbox_id"], timeout=60)
            # One exposure per (sandbox, port): a provider that assigns a URL
            # per exposure (Luxor) would otherwise create a new one per request.
            key = (sandbox.sandbox_id, port)
            upstream_url = _portal_urls.get(key)
            if upstream_url is None:
                upstream_url = _portal_urls[key] = (await sandbox.expose(port)).rstrip("/")
        except HTTPException:
            raise
        except Exception as exc:
            # Unreachable sandbox, or a port the provider cannot expose
            raise HTTPException(status_code=502, detail="sandbox not reachable") from exc
        url = f"{upstream_url}/{path}"
        if request.url.query:
            url += f"?{request.url.query}"
        headers = [
            (name, value) for name, value in request.headers.items()
            if name.lower() not in HOP_BY_HOP
        ]
        port_headers = getattr(sandbox, "traffic_headers_for", None)
        headers.extend((port_headers(port) if port_headers else sandbox.traffic_headers).items())
        body = await request.body()
        req = http_client.build_request(request.method, url, headers=headers, content=body)
        upstream = await http_client.send(req, stream=True, follow_redirects=False)
        resp_headers = {
            name: value for name, value in upstream.headers.multi_items()
            if name.lower() not in HOP_BY_HOP
        }
        # starlette 1.x responses take a mapping; duplicate Set-Cookie values
        # collapse (later wins) — acceptable for v0 portal usage.
        prefix = upstream_url
        location = resp_headers.get("location")
        if location:
            if location.startswith(prefix):
                resp_headers["location"] = f"/portal/{thread_id}/{port}" + location[len(prefix):]
            elif location.startswith("/"):
                resp_headers["location"] = f"/portal/{thread_id}/{port}{location}"
        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers=resp_headers,
            background=BackgroundTask(upstream.aclose),
        )

    @router.api_route("/portal/{thread_id}/{port}", methods=PORTAL_METHODS, include_in_schema=False)
    async def portal_root(thread_id: str, port: int, request: Request):
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/portal/{thread_id}/{port}/{query}", status_code=307)

    for _method in PORTAL_METHODS:
        router.add_api_route(
            "/portal/{thread_id}/{port}/{path:path}", _proxy, methods=[_method],
            include_in_schema=False, name=f"portal_{_method.lower()}",
        )

    return router


# Every element id the client looks up must exist in the served index.html.
# A stale app.js paired with a new index.html (or the reverse) otherwise fails
# in the browser with unrelated-looking errors such as
# "Cannot read properties of null (reading 'style')".
_REQUIRED_IDS = ("sidebar", "threadlist", "msgs", "input", "send", "composer",
                 "modal-overlay", "modal-select", "settings-pane", "toast")


def check_static_assets(directory: pathlib.Path = STATIC_DIR) -> list[str]:
    """Problems with the served web assets; empty when they are consistent."""
    problems = []
    for name in ("index.html", "app.js", "app.css", "vendor/marked.min.js"):
        path = directory / name
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"missing or empty: {name}")
    if problems:
        return problems
    html = (directory / "index.html").read_text(encoding="utf-8")
    missing = [i for i in _REQUIRED_IDS if f'id="{i}"' not in html]
    if missing:
        problems.append(f"index.html lacks ids the client uses: {', '.join(missing)}")
    return problems


def static_routes(router: APIRouter) -> APIRouter:
    for problem in check_static_assets():
        logger.error("web assets inconsistent: %s", problem)

    @router.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    # app.css / app.js / vendored marked.min.js (index.html links /static/...)
    router.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return router