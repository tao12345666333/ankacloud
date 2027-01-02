"""Environment-driven configuration for the ankacloud control plane.

Everything comes from environment variables (optionally loaded from .env).
LLM settings for the sandbox agents are taken from the OR_* variables
(OpenRouter) and translated into the env vars ankaloop's ``anka serve``
expects (ANKA_API_TYPE / ANKA_CHAT_MODEL / ANKA_OPENAI_BASE / OPENAI_API_KEY).
"""

import hashlib
import hmac
import json
import logging
import os
import pathlib
import secrets
from urllib.parse import urlparse

from dotenv import load_dotenv

from .sandbox.e2b import LEGACY_DEFAULT_TEMPLATE

load_dotenv()

logger = logging.getLogger(__name__)


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def _app_private_key() -> str:
    """GitHub App PEM from GITHUB_APP_PRIVATE_KEY_FILE (path) or inline."""
    path = _env("GITHUB_APP_PRIVATE_KEY_FILE")
    if path:
        try:
            return pathlib.Path(path).expanduser().read_text()
        except OSError as exc:
            logger.warning("GITHUB_APP_PRIVATE_KEY_FILE unreadable (%r); import-repos via App JWT disabled", exc)
            return ""
    # A systemd EnvironmentFile / .env cannot hold real newlines; accept "\n".
    return (_env("GITHUB_APP_PRIVATE_KEY", "") or "").replace("\\n", "\n")


def _parse_user_ids(value: str | None) -> tuple[int, ...]:
    """``"123, 456"`` -> ``(123, 456)``; non-numeric entries are dropped."""
    ids: list[int] = []
    for part in (value or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return tuple(ids)


def normalize_base_url(url: str) -> str:
    """Derive an OpenAI-compatible base URL from OR_URL or a provider base_url.

    The URL may be given either as a bare host root (https://openrouter.ai),
    an API root (https://openrouter.ai/api/v1) or a full chat completions
    endpoint (https://openrouter.ai/api/v1/chat/completions). The path in
    front of ``/chat/completions`` is kept: gateways that are not rooted at
    ``/v1`` (https://gw.example/inferences/v1/chat/completions) build their
    other routes (``/models``) from the same prefix.
    """
    base = url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base


class Config:
    """Snapshot of the control plane configuration."""

    def __init__(self) -> None:
        # The sandbox settings below are the environment fallback for
        # sandbox/settings.py: a value saved in the Web UI wins over them.
        # E2B: the environment-derived sandbox provider (sandbox/providers.py
        # uses it when no provider is stored in the Web UI).
        self.e2b_api_key: str = os.environ.get("E2B_API_KEY", "")
        self.e2b_domain: str | None = _env("E2B_DOMAIN")
        self.e2b_template: str = _env("E2B_TEMPLATE", "") or ""
        # The toggle only means something with a template set; the old
        # default template name (a placeholder, not a real template) does
        # not count as one.
        self.e2b_use_custom_template: bool = (
            _env("E2B_USE_CUSTOM_TEMPLATE", "0") == "1" and self.e2b_template != LEGACY_DEFAULT_TEMPLATE
        )

        self.sandbox_vcpu: int = int(_env("SANDBOX_VCPU", "2") or "2")
        self.sandbox_ram_mb: int = int(_env("SANDBOX_RAM_MB", "2048") or "2048")
        self.sandbox_timeout_seconds: int = int(_env("SANDBOX_TIMEOUT_SECONDS", "600") or "600")
        self.idle_pause_minutes: int = int(_env("IDLE_PAUSE_MINUTES", "10") or "10")
        self.paused_kill_hours: int = int(_env("PAUSED_KILL_HOURS", "24") or "24")

        # Per-turn budget / liveness. ankaloop caps bash calls per request
        # (DEFAULT_BASH_TOOL_LIMIT = 100) and then forces a final answer; a
        # long review task legitimately spends more, and treating the cap as
        # "out of budget" mid-task is what burned real work. 0 disables it.
        self.sandbox_bash_tool_limit: int = int(
            _env("SANDBOX_BASH_TOOL_LIMIT", "500") or "500"
        )
        # Provider reliability policy for sandbox agents. ankaloop retries only
        # transient failures (connection / timeout / 429 / 5xx) and never after
        # partial output; the defaults (120s, 2 retries) are easily exhausted
        # while a gateway flaps, so widen them explicitly.
        self.sandbox_llm_request_timeout_seconds: int = int(
            _env("SANDBOX_LLM_REQUEST_TIMEOUT_SECONDS", "600") or "600"
        )
        self.sandbox_llm_max_retries: int = int(_env("SANDBOX_LLM_MAX_RETRIES", "8") or "8")
        # Backoff between retries: ankaloop defaults to 0.5s, which with a
        # handful of retries still gives up within seconds. A loaded
        # gateway needs a longer retry window, not a different provider.
        self.sandbox_llm_retry_base_delay_seconds: float = float(
            _env("SANDBOX_LLM_RETRY_BASE_DELAY_SECONDS", "2.0") or "2.0"
        )
        # A turn whose frame stream goes silent this long is treated as stalled
        # and finalized through the dropped-stream recovery path instead of
        # leaving the thread busy forever. 0 disables the watchdog.
        #
        # An hour, like the dropped-stream window (threads.RECOVER_TIMEOUT_SECONDS):
        # a long turn must never be cut off within an hour, and the frames a
        # live turn produces are sparse — a tool execution emits one frame when
        # it starts and one when it ends, and the sandbox's keepalive pings are
        # dropped by ankaloop's HTTP client, so they do not count as frames.
        self.turn_stall_seconds: float = float(_env("TURN_STALL_SECONDS", "3600") or "3600")
        # How long a stalled turn is polled for its real outcome before it is
        # reported as turn.error. The stall already consumed the silence
        # window, so this is only the tail: together they still cover a turn
        # that runs for an hour and then settles.
        self.turn_stall_recover_seconds: float = float(
            _env("TURN_STALL_RECOVER_SECONDS", "600") or "600"
        )

        # Control plane
        self.db_path: str = _env("ANKACLOUD_DB", "./ankacloud.db") or "./ankacloud.db"
        self.web_token: str = _env("ANKACLOUD_WEB_TOKEN") or ""
        # Stable id this control plane tags its sandboxes with, so its orphan
        # sweep only touches sandboxes it created. Empty = generate once and
        # persist in SQLite (see instance.py).
        self.instance_id: str = _env("ANKACLOUD_INSTANCE_ID", "") or ""
        # Set by build_app() once the SQLite store exists: the Web UI's values
        # for a few settings win over the environment (see settings.py). None
        # in tests and in tools that build a Config without a store.
        self.settings_override = None
        self.host: str = _env("ANKACLOUD_HOST", "127.0.0.1") or "127.0.0.1"
        self.port: int = int(_env("ANKACLOUD_PORT", "8000") or "8000")
        # Public URL under which sandboxes can reach this control plane
        # (used later for the memory API callback). Optional for P0.
        self.public_url: str = _env("ANKACLOUD_PUBLIC_URL", "") or ""
        # Public URL sandboxes use for the memory API callback. Defaults to
        # public_url; set it separately when the Web UI lives on a private
        # network (e.g. tailscale) and only the token-guarded memory API is
        # exposed publicly (e.g. via a path-scoped Cloudflare tunnel).
        self._memory_public_url: str = _env("ANKACLOUD_MEMORY_PUBLIC_URL", "") or ""
        self.memory_token: str = _env("ANKACLOUD_MEMORY_TOKEN", "") or ""
        self.config_dir: str = _env("ANKACLOUD_CONFIG_DIR", "~/.config/ankaloop") or "~/.config/ankaloop"
        # With at most this many skills on the control plane, every thread
        # implicitly uses all of them (docs/SKILLS.md §5.6): at that size the
        # names fit in the prompt prefix and the per-thread picker is noise.
        # Above it, threads only get what they are explicitly bound to.
        self.skills_default_bind_max: int = int(_env("ANKACLOUD_SKILLS_DEFAULT_BIND_MAX", "20") or "20")
        # Memory dreamer (P3): minutes between consolidation passes; 0 disables.
        self.dream_interval_minutes: int = int(_env("DREAM_INTERVAL_MINUTES", "360") or "360")

        # Telegram channel (§3.6). No token = the channel does not start at all.
        self.telegram_bot_token: str = _env("TELEGRAM_BOT_TOKEN", "") or ""
        # Whitelist of Telegram user ids; empty = nobody (fail closed).
        self.telegram_allowed_user_ids: tuple[int, ...] = _parse_user_ids(
            _env("TELEGRAM_ALLOWED_USER_IDS", "")
        )
        # Streamed replies: edit the placeholder at most this often (Telegram
        # allows about one edit per second per chat) and only once this many
        # new characters accumulated.
        self.telegram_stream_interval_seconds: float = float(
            _env("TELEGRAM_STREAM_INTERVAL_SECONDS", "1.5") or "1.5"
        )
        self.telegram_stream_min_chars: int = int(_env("TELEGRAM_STREAM_MIN_CHARS", "40") or "40")

        # GitHub credentials (§4/§7): P2 adds the GitHub App user token;
        # GITHUB_TOKEN (PAT) stays as fallback/debug.
        self.github_token: str = _env("GITHUB_TOKEN", "") or ""
        self.github_app_client_id: str = _env("GITHUB_APP_CLIENT_ID", "") or ""
        self.github_app_client_secret: str = _env("GITHUB_APP_CLIENT_SECRET", "") or ""
        # App id + private key: only needed to list the repos the App is
        # installed on and to link its installation settings (import-repos).
        self.github_app_id: str = _env("GITHUB_APP_ID", "") or ""
        self.github_app_slug: str = _env("GITHUB_APP_SLUG", "") or ""
        # The PEM may be given inline (literal "\n" is unescaped) or as a path
        # in GITHUB_APP_PRIVATE_KEY_FILE: a multi-line value cannot live in a
        # systemd EnvironmentFile, so the path form is what deploys use.
        self.github_app_private_key: str = _app_private_key()
        self.sandbox_setup_timeout_seconds: int = int(_env("SANDBOX_SETUP_TIMEOUT_SECONDS", "900") or "900")
        # Empty = use the GitHub profile of the credential (§5).
        self.git_author_name: str = _env("GIT_AUTHOR_NAME", "") or ""
        self.git_author_email: str = _env("GIT_AUTHOR_EMAIL", "") or ""

        # LLM settings forwarded into every sandbox.
        self.llm_api_type: str = _env("ANKA_API_TYPE", "openai") or "openai"
        self.llm_model: str = _env("OR_MODEL", _env("ANKA_CHAT_MODEL", "gpt-5.5") or "gpt-5.5") or "gpt-5.5"
        or_key = _env("OR_KEY", _env("OPENAI_API_KEY")) or ""
        or_url = _env("OR_URL") or ""
        self.llm_api_key: str = or_key
        self.llm_base_url: str = _env("ANKA_OPENAI_BASE") or (normalize_base_url(or_url) if or_url else "")
        # Optional reasoning-effort hint forwarded to sandbox ankaloop clients
        # (same variable name ankaloop reads: ANKA_REASONING_EFFORT).
        # Defaults to high: the gateway only emits reasoning deltas when an
        # effort is requested, and reasoning on its own channel is what
        # ankaloop 0.18's separation relies on. Set the env var to override
        # (e.g. "none" or "auto").
        self.llm_reasoning_effort: str = _env("ANKA_REASONING_EFFORT", "high") or "high"

    def sandbox_envs(self, provider: dict | None = None) -> dict[str, str]:
        """Env vars injected into every sandbox for `anka serve`.

        ``provider`` is the resolved provider (None = env-derived settings);
        its api key also goes into OPENAI_API_KEY, the fallback the openai /
        openai_responses / gmi clients read — the rendered config.toml carries
        it in the provider profile for every other api_type.

        Note: ankaloop's server reads ANKA_API_KEY (--api-key / [server.auth]);
        ANKA_SERVER_API_KEY is the client-side helper variable and is NOT what
        the server uses (see ankaloop cli.py).
        """
        p = provider or self.env_provider()
        envs = {
            "ANKA_API_TYPE": p["api_type"],
            "ANKA_CHAT_MODEL": p["model"],
            "ANKA_API_KEY": secrets.token_hex(24),  # per-sandbox random key
            "ANKA_HOST": "0.0.0.0",
            "ANKA_PORT": "8080",
        }
        if p["base_url"]:
            envs["ANKA_OPENAI_BASE"] = p["base_url"]
        if p["api_key"]:
            envs["OPENAI_API_KEY"] = p["api_key"]
        if self.llm_reasoning_effort:
            envs["ANKA_REASONING_EFFORT"] = self.llm_reasoning_effort
        return envs

    @property
    def memory_public_url(self) -> str:
        """Memory callback URL: ANKACLOUD_MEMORY_PUBLIC_URL, else public_url."""
        if self.settings_override is not None:
            return self.settings_override.memory_public_url()
        return self._memory_public_url or self.public_url

    @property
    def effective_memory_token(self) -> str:
        """The memory HMAC key: the Web UI's value, else ANKACLOUD_MEMORY_TOKEN.

        Read through the override on every access so saving it in the Web UI
        applies to the next sandbox and the next memory request, without a
        restart.
        """
        if self.settings_override is not None:
            return self.settings_override.memory_token()
        return self.memory_token

    def memory_url(self, sandbox: object | None = None) -> str:
        """Base URL sandboxes use to reach this control plane.

        ``ANKACLOUD_MEMORY_PUBLIC_URL`` wins. Otherwise the sandbox's own view
        of the control plane is used when its provider has one (Docker: the
        host gateway, or the control plane's container on a shared network),
        which is what makes a local stack work with no public URL at all.
        Without that, a loopback ``ANKACLOUD_PUBLIC_URL`` (the local-dev
        default) is unreachable from a sandbox — there ``127.0.0.1`` is the
        sandbox itself — so it is swapped for the sandbox's own host for the
        control-plane port. With no ``ANKACLOUD_PUBLIC_URL`` at all, the
        sandbox's host is the only guess there is, and memory stays local only
        when the provider cannot give one (see ``render_sandbox_config_toml``).
        """
        base = self.memory_public_url.rstrip("/")
        parsed = urlparse(base) if base else None
        port = (parsed.port if parsed else None) or int(_env("ANKACLOUD_PORT", "8000") or "8000")
        if base and (parsed.hostname or "") not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            return base
        local = getattr(sandbox, "control_plane_url", None) if sandbox is not None else None
        if local is not None:
            url = local(port)
            if url:
                return url
        if not base:
            if sandbox is None:
                return base
            # Nothing configured: the sandbox's own host for this port is the
            # only address it could reach the control plane on.
            url = getattr(sandbox, "url_for", None)
            return url(port) if url else ""
        url = getattr(sandbox, "url_for", None)
        if url is None:
            return base
        return url(port)

    def thread_memory_token(self, thread_id: str) -> str:
        """Per-thread memory API token: HMAC(ANKACLOUD_MEMORY_TOKEN, thread_id).

        A sandbox only ever holds its own thread's token, so it can only reach
        its own thread's memory scope. Empty when no memory token is set.
        """
        key = self.effective_memory_token
        if not key:
            return ""
        return hmac.new(key.encode(), thread_id.encode(), hashlib.sha256).hexdigest()

    def env_provider(self) -> dict:
        """The env-derived LLM settings, shaped like a stored provider row.

        Fallback when neither the thread's project nor the control plane has
        a default provider (see providers.resolve_provider).
        """
        return {
            "api_type": self.llm_api_type,
            "base_url": self.llm_base_url,
            "model": self.llm_model,
            "api_key": self.llm_api_key,
            "context_window": None,
            "output_limit": None,
            "reasoning_effort": self.llm_reasoning_effort,
        }

    def render_sandbox_config_toml(self, thread_id: str | None = None,
                                   provider: dict | None = None,
                                   memory_base_url: str | None = None,
                                   mcp_servers: list[dict] | None = None,
                                   agent_api_key: str | None = None) -> str:
        """Minimal ~/.config/ankaloop/config.toml for sandbox agents.

        Required: ankaloop's built-in default config sets
        ``[chat] active_provider = "gmi"`` (base_url api.gmi-serving.com), which
        silently overrides the ANKA_* env vars when no config.toml exists.

        ``provider`` is the resolved provider (a providers row); None renders
        the env-derived settings (``env_provider``). It becomes the
        ``default`` provider profile, which ankaloop copies over the top-level
        ``[chat]`` fields — so the profile must carry ``api_type`` too, or
        ankaloop resets it to None.

        The profile carries the api key as well: ankaloop only falls back to
        the OPENAI_API_KEY env var for ``openai`` / ``openai_responses`` /
        ``gmi`` clients, and raises MissingApiKeyError for every other
        ``api_type`` (anthropic, gemini, ...). The sandbox already holds the
        key in its env, so the file is the same trust boundary, and this is
        where ankaloop's own config keeps provider keys.

        ``model_config`` is only rendered when the provider sets a limit: the
        sandbox's ankaloop has no models.dev database, so an explicit value is
        the only way to size a model the heuristics get wrong — but a made-up
        default would claim a context window the model does not have, skip
        compaction and send a max_tokens the provider rejects. Unset limits
        therefore leave ankaloop's own resolution (heuristics) in charge.

        With a ``thread_id``, ANKACLOUD_MEMORY_TOKEN, and a memory URL — the
        configured one, or the sandbox's own host when it has one — the
        agent's memory goes to the control plane's thread-scoped memory API
        (``[memory] backend = "http"``); otherwise the sandbox keeps
        ankaloop's local memory.

        ``mcp_servers`` (rows from ``resolve_mcp_servers``) become
        ``[servers.<name>]`` entries plus the ``[chat]`` fields that select
        them; ``None`` renders no MCP section at all (the tests' and the
        bootstrap template's config), and an empty list turns MCP tools off
        explicitly (see ``mcp.render_mcp_config_toml``).
        """
        p = provider or self.env_provider()
        # json.dumps: a JSON string is a valid TOML basic string, and provider
        # fields are user input (quotes, backslashes).
        api_type, base_url, model, api_key = (
            json.dumps(p[k] or "") for k in ("api_type", "base_url", "model", "api_key")
        )
        name = "default"
        lines = []
        if agent_api_key:
            # Keep the same key in env and the durable server config. Some
            # providers do not reliably preserve create-time env across
            # process starts or resume; the config is chmod 600, like the
            # memory and LLM credentials below.
            lines += ["[server.auth]", "enabled = true", f"api_key = {json.dumps(agent_api_key)}", ""]
        lines += [
            "[chat]",
            f"api_type = {api_type}",
            f"base_url = {base_url}",
            f"model = {model}",
            f'active_provider = "{name}"',
            # ankaloop defaults this to 900s and cancels any longer turn with
            # "Turn reached the 900s cancellation deadline". Long tasks must
            # run to completion, so disable it; the control plane already
            # bounds turns via the reconciler's sandbox-timeout extension.
            "turn_deadline_seconds = 0",
            # ankaloop stops honouring bash after 100 calls per request
            # (DEFAULT_BASH_TOOL_LIMIT) and then forces a final answer, which
            # truncates long review/fix tasks mid-flight. Raise it explicitly
            # instead of inheriting the implicit default.
            f"bash_tool_limit = {int(self.sandbox_bash_tool_limit)}",
            # Wider provider reliability policy for flapping gateways: only
            # transient errors (connection/timeout/429/5xx) are retried, and
            # never after partial output.
            f"request_timeout_seconds = {self.sandbox_llm_request_timeout_seconds}",
            f"max_retries = {int(self.sandbox_llm_max_retries)}",
            f"retry_base_delay_seconds = {self.sandbox_llm_retry_base_delay_seconds}",
        ]
        if mcp_servers is not None:
            # ankaloop defaults mcp_tools_enabled to true and mcp_servers to
            # "all configured": a thread with no servers must say so, or an
            # older config.toml would keep offering them.
            lines += ["mcp_tools_enabled = " + ("true" if mcp_servers else "false")]
            if mcp_servers:
                lines.append("mcp_servers = [" + ", ".join(json.dumps(s["name"]) for s in mcp_servers) + "]")
        lines += [
            "",
            f"[chat.providers.{name}]",
            f"api_type = {api_type}",
            f"base_url = {base_url}",
            f"model = {model}",
        ]
        if p.get("api_key"):
            lines.append(f"api_key = {api_key}")
        # In the profile, not [chat]: ankaloop copies the active profile over
        # the top-level fields, so a profile without it would erase it. The
        # provider's effort wins; the env fallback is already in
        # ``env_provider`` (same rule as the home agent and dreamer).
        effort = (p.get("reasoning_effort") or "").strip() or self.llm_reasoning_effort
        if effort:
            lines.append(f"reasoning_effort = {json.dumps(effort)}")
        limits = [(k, p[k]) for k in ("context_window", "output_limit") if p.get(k)]
        supports_images = p.get("supports_images")
        if limits or supports_images is not None:
            # No provider_id: it is a models.dev provider ID, not the model.
            # model_id must equal model, or ankaloop silently drops the whole
            # model_config.
            lines += ["", f"[chat.providers.{name}.model_config]", f"model_id = {model}"]
            lines += [f"{key} = {value}" for key, value in limits]
            if supports_images is not None:
                lines.append(f"supports_images = {'true' if supports_images else 'false'}")
        lines.append("")
        if thread_id and self.effective_memory_token and (self.memory_public_url or memory_base_url):
            lines += [
                "[memory]",
                'backend = "http"',
                # json.dumps: a JSON string is a valid TOML basic string.
                f"url = {json.dumps((memory_base_url or self.memory_url()).rstrip('/') + '/api/memory/threads/' + thread_id)}",
                f"token = {json.dumps(self.thread_memory_token(thread_id))}",
                "",
            ]
        if mcp_servers is not None:
            from .mcp import render_mcp_config_toml

            # Last: [servers.*] tables cannot be interleaved with the
            # [chat.*] ones above.
            lines += [render_mcp_config_toml(mcp_servers)]
        return "\n".join(lines)