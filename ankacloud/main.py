"""ankacloud control plane entrypoint.

Usage: uv run python -m ankacloud.main   (or: uv run ankacloud)
"""

import asyncio
import logging
import os
import pathlib
from contextlib import asynccontextmanager

from ankaloop.memory import MemoryManager
from fastapi import FastAPI, Request

from . import __version__
from .channels.notify import CompletionNotifier
from .channels.telegram import TelegramChannel
from .config import Config
from .events import EventBus
from .github.apps import AppRepos, list_app_repos
from .github.credentials import CredentialsResolver, PatCredentials, UserTokenCredentials
from .github.oauth import create_oauth_router
from .home.agent import HomeAgentService
from .home.mcp import HomeMcpService
from .mcp import McpService
from .memory.api import create_memory_router
from .memory.dreamer import MemoryDreamerLoop
from .web.memory import create_memory_ui_router
from .projects import ProjectService
from .providers import ProviderService
from .settings import SettingsService
from .skills import SkillService
from .reconciler import Reconciler
from .runner import AgentRunner
from .sandbox.providers import SandboxProviderService
from .sandbox.settings import SandboxSettings
from .store import Store
from .threads import ThreadService
from .titles import TitleService
from .web.routes import create_web_router, static_routes

logger = logging.getLogger("ankacloud")

#: HTTP client libraries log every request at INFO, including the full URL.
#: Telegram's Bot API URL embeds the bot token, so these loggers stay at
#: WARNING and credentials never reach the service log. ankacloud's own
#: loggers keep ``ANKACLOUD_LOG_LEVEL``.
_QUIET_LOGGERS = ("httpx", "httpx2", "httpcore")


def _configure_logging() -> None:
    logging.basicConfig(level=os.environ.get("ANKACLOUD_LOG_LEVEL", "INFO"))
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def _is_app_shell(request: Request, response) -> bool:
    """The web UI's HTML entry points (``/`` and nothing under /api)."""
    return (request.method == "GET"
            and not request.url.path.startswith("/api")
            and (response.headers.get("content-type") or "").startswith("text/html"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle (replaces deprecated on_event handlers)."""
    reconciler_task = asyncio.create_task(app.state.reconciler.run_forever())
    # Surface outcomes of turns that were running when the previous
    # control-plane process died, instead of leaving a stuck spinner.
    sweep_task = asyncio.create_task(app.state.threads.sweep_interrupted_turns())
    dreamer_task = asyncio.create_task(app.state.dreamer.run_forever())
    try:
        await app.state.home.start()
        # Telegram needs the home agent running (it is the default responder).
        await app.state.telegram.start()
        yield
    finally:
        for task in (reconciler_task, sweep_task, dreamer_task):
            task.cancel()
        await app.state.telegram.stop()
        await app.state.home.stop()
        # Spans still open belong to the turns that just stopped; write them
        # before the connection goes away.
        await app.state.threads.bus.aclose()
        app.state.store.close()


def build_app(config: Config | None = None) -> FastAPI:
    config = config or Config()
    _configure_logging()

    # ankaloop resolves its config dir at import time from XDG_CONFIG_HOME,
    # while the control plane owns ANKACLOUD_CONFIG_DIR (memory/skills source
    # of truth, profile push, GitHub token file). Point ankaloop at the same
    # directory so the memory API, the memory UI and profile push all see one
    # source of truth instead of silently splitting into two. Each ankaloop
    # module binds its own CONFIG_DIR copy at import time; the embedded home
    # agent also needs agent (session files), event_bus (task timelines) and
    # skills (skill discovery) pointed there.
    import ankaloop.agent as ankaloop_agent
    import ankaloop.event_bus as ankaloop_event_bus
    import ankaloop.memory as ankaloop_memory
    import ankaloop.skills as ankaloop_skills

    config_dir = pathlib.Path(config.config_dir).expanduser()
    for module in (ankaloop_memory, ankaloop_agent, ankaloop_event_bus, ankaloop_skills):
        module.CONFIG_DIR = config_dir

    store = Store(config.db_path)
    bus = EventBus(store)
    # Web-owned settings (SQLite) fall back to the environment; the Telegram
    # channel reads both through it, so saving in the UI needs no restart.
    settings = SettingsService(store, os.environ.get)
    # A few settings (the memory token and its URLs) are read from Config deep
    # inside request handling; point Config at the same service so a value
    # saved in the Web UI applies without a restart.
    config.settings_override = settings
    projects = ProjectService(store)
    providers = ProviderService(store)
    mcp = McpService(store)
    skills = SkillService(config.config_dir)
    # Credentials (§9.2): GitHub App user token when authorized, PAT
    # (GITHUB_TOKEN) as fallback, else none. Resolution happens per call, so
    # completing OAuth in the web UI takes effect without a restart.
    user_credentials = (
        UserTokenCredentials(config)
        if config.github_app_client_id and config.github_app_client_secret
        else None
    )
    pat_credentials = PatCredentials(config.github_token) if config.github_token else None
    credentials = CredentialsResolver(user_credentials, pat_credentials)
    sandbox_providers = SandboxProviderService(store, config, os.environ.get)
    # No channel here: the runner builds the E2B Secrets channel per thread
    # from the provider its sandbox runs on (sandbox/providers.py), falling
    # back to E2B_API_KEY / E2B_DOMAIN — editing a provider needs no restart.
    runner = AgentRunner(config, sandbox_providers, store=store, events=bus,
                         credentials=credentials)
    dreamer = MemoryDreamerLoop(config, store=store)
    titles = TitleService(config, store, bus)
    threads = ThreadService(config, store, bus, runner, dreamer=dreamer, titles=titles)
    # The control plane is the memory server, not an HTTP client of the
    # sandbox whose config.toml happens to be present in XDG_CONFIG_HOME.
    # HomeMemoryTool resolves the same process-wide manager, so replace the
    # singleton as well as the local reference to keep every consumer aligned.
    memory = MemoryManager()
    ankaloop_memory._memory_manager = memory
    ankaloop_memory._memory_manager_project_root = None
    home = HomeAgentService(config, store, bus, threads, memory, memory_write_lock=dreamer.write_lock,
                            skills=skills, mcp=mcp, home_mcp=HomeMcpService(store))
    threads.on_turn_complete = home.notify_thread_complete
    # Chat channel (§3.6): absent without TELEGRAM_BOT_TOKEN; the home agent's
    # notify slot (scheduled results, [system] summaries) goes to Telegram.
    telegram = TelegramChannel(config, store, threads, bus, home, settings=settings)
    if telegram.enabled:
        home.notify = telegram.notify
    # "Thread finished" pushes go out on a bot of their own (Settings →
    # Notifications), so they never share the channel's long-polling bot.
    notifier = CompletionNotifier(settings, store)
    threads.on_turn_finished = notifier.on_turn_finished
    app = FastAPI(title="ankacloud", version=__version__, lifespan=lifespan)
    app.state.store = store
    app.state.threads = threads
    app.state.skills = skills
    app.state.mcp = mcp
    app.state.dreamer = dreamer
    app.state.titles = titles
    app.state.bus = bus
    app.state.runner = runner
    app.state.home = home
    app.state.telegram = telegram
    app.state.notifier = notifier
    app.state.settings = settings
    app.state.sandbox_providers = sandbox_providers
    app.state.sandbox_settings = SandboxSettings(store, os.environ.get)

    # Optional bearer auth for the web API (dev mode when unset). Guards
    # /api/* (except the memory API, which has its own token) and /portal/*;
    # the live event stream (EventSource) and portal pages open in contexts
    # where a browser cannot set an Authorization header, so every guarded
    # path also accepts ?t=<token>.
    @app.middleware("http")
    async def web_auth(request: Request, call_next):
        expected = config.web_token
        path = request.url.path
        # Segment-bounded, not a bare prefix: /api/memoryx/* is a web route.
        is_memory = path == "/api/memory" or path.startswith("/api/memory/")
        guarded = (path.startswith("/api") and not is_memory) or path.startswith("/portal")
        if expected and guarded:
            auth = request.headers.get("Authorization", "")
            if auth != f"Bearer {expected}" and request.query_params.get("t") != expected:
                from fastapi.responses import JSONResponse

                return JSONResponse(status_code=401, content={"detail": "invalid token"})
        response = await call_next(request)
        # The web app is served from one process with no asset hashing, so an
        # upgrade replaces index.html, app.js and app.css in place. Both must
        # revalidate: caching the HTML alone pairs a new app.js with an old
        # DOM (or the reverse), which fails in ways that look unrelated
        # ("Cannot read properties of null (reading 'style')"). ``no-cache``
        # still allows a 304, so this costs one conditional request.
        if request.url.path.startswith("/static") or _is_app_shell(request, response):
            response.headers["Cache-Control"] = "no-cache"
        return response

    async def app_repos() -> AppRepos:
        return await list_app_repos(config, await credentials.token_for(None))

    app.include_router(create_web_router(threads, projects, skills=skills, providers=providers,
                                         mcp=mcp, home=home, app_repos=app_repos,
                                         settings=settings, telegram=telegram, notifier=notifier,
                                         sandbox_providers=sandbox_providers,
                                         sandbox_settings=app.state.sandbox_settings))
    app.include_router(create_memory_router(config, memory, thread_lookup=store.get_thread))
    app.include_router(create_memory_ui_router(memory, dreamer.write_lock))
    if user_credentials is not None:
        app.include_router(create_oauth_router(config))

    reconciler = Reconciler(config, store, runner, threads=threads)
    app.state.reconciler = reconciler

    static_routes(app)

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": __version__}

    return app


app = build_app()


def main() -> None:
    import uvicorn

    config = Config()
    # Grace period for open connections (SSE streams never end on their own).
    # Without it uvicorn waits indefinitely on SIGTERM and systemd has to
    # SIGKILL after TimeoutStopSec, making every restart take 90+ seconds.
    uvicorn.run(app, host=config.host, port=config.port,
                timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()