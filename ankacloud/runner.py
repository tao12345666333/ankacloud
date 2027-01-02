"""AgentRunner: control-plane wrapper around `anka serve` inside a sandbox.

Facts this relies on (ankaloop 0.16):
- `GET /sessions/{id}` 404s after a serve restart even though the session
  snapshot file exists on disk; `POST /sessions` with the same session_id
  makes `Agent` load `~/.config/ankaloop/sessions/<id>.json` again.
  -> ensure_session(): GET first, POST on 404.
- A dropped stream stops forwarding but the turn keeps running; the turn can
  be polled via `GET /sessions/{id}/turns/{turn_id}`.
- A provider that can pause preserves filesystem + memory, so pause/resume
  keeps sessions; one that cannot is killed when idle and the session is
  restored from the control-plane backup (see ``sandbox/catalog.py``).
"""

import asyncio
import json
import logging
import os
import shlex

import httpx
from ankaloop.client import AnkaloopClient, SessionNotFoundError

from .attachments import SANDBOX_ATTACHMENT_DIR, sanitize_filename
from .config import Config
from .github.channel import secrets_channel
from .github.credentials import GitHubAuthRequired
from .mcp import resolve_mcp_servers
from .providers import merge_model, resolve_provider
from .sandbox.providers import SandboxProviderService, env_sandbox_provider
from .sandbox.settings import SandboxSettings
from .settings import thread_link

logger = logging.getLogger(__name__)

AGENT_PORT = 8080
REPO_DIR = "/home/user/workspace/repo"
SESSION_FILE = "/home/user/.config/ankaloop/sessions/{session_id}.json"

# Prompt streaming relies on the server's keepalive ping frames (ankaloop
# >= 0.17) to keep the wire warm during long tool executions, so the read
# timeout between frames is unbounded; connect/write/pool stay bounded.
# The separate prompt_timeout knob still bounds non-streaming requests.
STREAM_TIMEOUT = httpx.Timeout(30.0, read=None)


class SteerUnsupported(RuntimeError):
    """The sandbox's ankaloop server has no steer endpoint (older release)."""


class SteerUnavailable(RuntimeError):
    """The thread's sandbox cannot take a steer right now."""


class SandboxHTTPError(RuntimeError):
    """The sandbox's ankaloop API answered a request with an HTTP error.

    Carries the status code and response body so recovery callers can tell a
    fatal client/auth error (4xx) from a transient server error (5xx) and show
    the sandbox's own message instead of a bare ``httpx.HTTPStatusError``.
    """

    def __init__(self, status_code: int, body: str = ""):
        self.status_code = status_code
        self.body = body
        detail = body.strip()
        message = f"sandbox returned HTTP {status_code}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


def _error_detail(resp: httpx.Response):
    """The ``detail`` field of an ankaloop error response, or None."""
    try:
        return resp.json().get("detail")
    except Exception:
        return None


def session_cwd(thread: dict) -> str:
    """Per-thread session cwd: the repo when one is attached, else $HOME."""
    if thread.get("project_id") or thread.get("repo_url"):
        return REPO_DIR
    return "/home/user"


def _snapshot_dict(data: str | None) -> dict | None:
    """Parse a session snapshot; a backup must be a JSON object."""
    if not data:
        return None
    try:
        value = json.loads(data)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _snapshot_revision(data: str | None) -> int | None:
    """Extract the revision from a session snapshot JSON, or None."""
    value = _snapshot_dict(data)
    if value is None:
        return None
    revision = value.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        return revision
    return None


def with_thread_skills(text: str, skills: list[str] | None) -> str:
    """Prefix a prompt with the thread's bound skills (docs/SKILLS.md §5.3).

    ankaloop builds the skills section of the system prompt from
    ``user_input`` each turn, so the names have to travel with the message.
    They score as relevant (name overlap), which gives the skill an overview
    plus its Location instead of the whole body; the agent then reads
    ``SKILL.md`` itself. Slash commands are left alone: ankaloop routes
    ``/skill:<name>`` on the raw text and a prefix would turn it into an
    ordinary prompt.
    """
    names = [n for n in (skills or []) if n]
    if not names or text.lstrip().startswith("/"):
        return text
    return f"[skills: {', '.join(names)}]\n{text}"


def thread_url(config: Config, thread_id: str) -> str:
    """Value for the Ankacloud-Thread trailer (§5)."""
    return thread_link(config.public_url, thread_id)


def _agent_headers(sandbox, api_key: str, *, authorization: bool = True) -> dict[str, str]:
    """Headers for a call to the sandbox's agent API.

    ``traffic_headers`` carries provider proxy tokens; ``api_key_headers`` can
    repeat the agent key in a header a proxy cannot strip. ``authorization``
    adds the standard bearer header; an AnkaloopClient call may pass
    ``authorization=False`` because the client adds it from ``api_key``.
    """
    headers = dict(sandbox.traffic_headers)
    extra = getattr(sandbox, "api_key_headers", None)
    if extra is not None:
        headers.update(extra(api_key or ""))
    if authorization and api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


class AgentRunner:
    def __init__(self, config: Config, provider: SandboxProviderService | None = None, store=None,
                 events=None, credentials=None, channel=None) -> None:
        self.config = config
        # Which runtime a sandbox runs on is decided per thread (see
        # SandboxProviderService.for_thread); without a store only the
        # environment-derived E2B provider exists.
        if provider is None:
            provider = SandboxProviderService(store, config) if store is not None else None
        self.providers = provider
        self.env_provider = env_sandbox_provider(config)
        self.store = store
        self.sandbox_settings = SandboxSettings(store, os.environ.get) if store is not None else None
        self.events = events  # EventBus | None: sandbox.setup progress events
        self.credentials = credentials  # github.credentials.GitHubCredentials | None
        # github.channel.SecretsChannel | None. The app passes none: the
        # channel is resolved per thread from its sandbox provider (_channel_for),
        # so a key edited in the Web UI applies to the next sandbox.
        self.channel = channel

    @property
    def sandbox_timeout_seconds(self) -> int:
        """Sandbox TTL: stored Web setting first, env fallback, config without a store."""
        if self.sandbox_settings is not None:
            return self.sandbox_settings.timeout_seconds
        return self.config.sandbox_timeout_seconds

    # -- providers -------------------------------------------------------

    def _project_of(self, thread: dict) -> dict | None:
        if thread.get("project_id") and self.store is not None:
            return self.store.get_project(thread["project_id"])
        return None

    def provider_for(self, thread: dict, project: dict | None = None):
        """The live provider a thread's sandbox is created by or connected through."""
        if self.providers is None:
            return self.env_provider
        return self.providers.for_thread(thread, project if project is not None else self._project_of(thread))

    def thread_llm_provider(self, provider: dict | None, thread: dict) -> dict | None:
        """The LLM provider + model a thread's sandbox runs on.

        A thread created with an explicit selection uses that whole
        ``provider_models`` row — its model, context_window / output_limit and
        reasoning_effort travel together with its provider's endpoint, because
        ankaloop's size heuristics guess wrong for custom model names and only
        an explicit row sizes them right. Unset (and old thread rows): the
        resolved provider and its default model, exactly as before. A
        thread-level effort override applies on top of either. A selected
        model that has since been removed falls back to the resolved default.
        """
        selected = (thread.get("llm_model_id") or "").strip()
        effort = (thread.get("llm_effort") or "").strip()
        if selected and self.store is not None:
            found = self.store.get_provider_model(selected)
            if found is not None:
                provider = merge_model(*found)
            else:
                logger.warning("thread %s: selected model %s is gone; using the resolved default",
                               thread["id"], selected)
        if not effort:
            return provider
        if provider is None:
            provider = self.config.env_provider()
        return {**provider, "reasoning_effort": effort}

    def _channel_for(self, thread: dict, provider=None):
        """The GitHub secrets channel for the thread's sandbox, or None.

        Resolved per call from the provider the thread's sandbox runs on (the
        same E2B key/domain), so saving a provider in the Web UI needs no
        restart. None means the provider is not E2B: there are no E2B Secrets
        to write for it, so the caller skips the injection.
        """
        if self.channel is not None:
            return self.channel
        return secrets_channel(provider if provider is not None else self.provider_for(thread), self.config)

    # -- sandbox lifecycle -----------------------------------------------

    async def ensure_ready(self, thread: dict) -> tuple[object, str]:
        """Return (sandbox_handle, api_key) with a healthy anka serve running.

        ``thread`` is the caller's copy of the row; the store is the truth
        (the reconciler writes there), so its sandbox fields are refreshed
        first — a stale "running" would otherwise make a killed sandbox look
        alive, or a recreated one look lost.
        """
        self._refresh_sandbox_fields(thread)
        api_key = thread.get("sandbox_api_key")
        was_paused = thread.get("sandbox_state") == "paused"
        sandbox = None
        resumed = False
        if thread.get("sandbox_id") and thread["sandbox_state"] in ("running", "paused"):
            # §9.2: rotate the GitHub token before resuming so a push during
            # this turn does not fail on an expiring secret.
            await self._rotate_if_needed(thread)
            sandbox = await self._connect_or_lose(thread)
            if sandbox is not None:
                # A paused provider resumes on connect; re-expose only if the
                # recorded preview URL is gone with it.
                await self._ensure_agent_url(sandbox, thread, reused=not was_paused)
            resumed = sandbox is not None and was_paused
            if resumed:
                # The sandbox is running again: keep the row in sync so the
                # reconciler can extend it during a turn and pause it again
                # once the thread is idle.
                await self._update(thread, sandbox_state="running")
        if sandbox is None:
            sandbox, api_key = await self._create(thread)
        await self._ensure_agent_url(sandbox, thread)
        await sandbox.wait_ready(timeout=120)
        if resumed:
            # Sandbox came back from pause: give the repo a chance to restore
            # per-thread state (.agents/resume, same conventions as setup).
            # The profile is NOT re-pushed: skills and other profile entries
            # only change for sandboxes created later (docs/SKILLS.md §5.5).
            # MCP servers are the same: config.toml is rendered once, at
            # creation, and a paused sandbox resumes on exactly the servers
            # (and the secrets in them) it was created with — editing a server
            # never reaches a sandbox that already exists (docs/DESIGN.md §9).
            await self._run_resume(sandbox, thread)
        await self._ensure_session(sandbox, thread, api_key or "", restore=bool(thread.get("session_backup")))
        return sandbox, api_key or ""

    def _refresh_sandbox_fields(self, thread: dict) -> None:
        if self.store is None or not thread.get("id"):
            return
        row = self.store.get_thread(thread["id"])
        if row is None:
            return
        for key in ("sandbox_id", "sandbox_provider_id", "sandbox_state", "sandbox_api_key",
                    "agent_url", "github_secret"):
            thread[key] = row.get(key)

    async def _ensure_agent_url(self, sandbox, thread: dict, *, reused: bool = False) -> None:
        """Give the handle an ``agent_url`` for providers that assign one per exposure.

        E2B derives it from the sandbox id; Luxor hands out a preview URL when
        a port is exposed. The URL is recorded on the thread, so a paused
        sandbox that resumes with its URL intact does not expose the port
        again — every exposure counts against the workspace's limit.
        """
        if getattr(sandbox, "agent_url", None) is not None:
            return
        url = thread.get("agent_url") if reused else None
        if not url:
            url = await sandbox.expose(AGENT_PORT)
            await self._update(thread, agent_url=url)
        sandbox.agent_url = url

    @staticmethod
    def _bootstrap_for(sandbox_provider) -> bool | None:
        """Whether the sandbox must install ankaloop itself after create.

        E2B decides this per provider (a template whose start command already
        runs ``anka serve`` does not need it); other providers always bootstrap
        their runtime. ``None`` lets the provider decide.
        """
        decide = getattr(sandbox_provider, "self_starting", None)
        return None if decide is None else not decide()

    def _sandbox_config_toml(self, thread: dict, provider: dict | None, sandbox=None) -> str:
        """The thread's config.toml: LLM provider, memory and its MCP servers."""
        mcp_servers = resolve_mcp_servers(self.store, thread) if self.store is not None else []
        return self.config.render_sandbox_config_toml(
            thread["id"], provider, memory_base_url=self.config.memory_url(sandbox),
            mcp_servers=mcp_servers, agent_api_key=thread.get("sandbox_api_key"),
        )

    async def _rotate_if_needed(self, thread: dict) -> None:
        """Refresh the user token and update this thread's secrets if expiring.

        The token is shared across threads; the reconciler refreshes once and
        updates all running threads' secrets, this only handles the thread
        being resumed.
        """
        prefix = thread.get("github_secret")
        creds = self.credentials
        if not prefix or creds is None:
            return
        # Rotation is per thread: it targets the provider this sandbox runs
        # on, which for an E2B sandbox is an E2B provider.
        channel = self._channel_for(thread)
        if channel is None:
            return
        expires_soon = getattr(creds, "expires_soon", None)
        refresh = getattr(creds, "refresh", None)
        if expires_soon is None or refresh is None or not expires_soon():
            return
        try:
            token = await refresh()
        except GitHubAuthRequired as exc:
            logger.warning("token rotation for %s skipped: %s", thread["id"], exc)
            await self._setup_event(thread["id"], "github", ok=False, exit_code=None,
                                    log_tail="GitHub authorization expired — "
                                             "reconnect GitHub from the web UI")
            return
        except Exception as exc:
            logger.warning("token refresh for %s failed: %r", thread["id"], exc)
            return
        try:
            await channel.update(prefix, token.value)
        except Exception as exc:
            logger.warning("secret rotation for %s failed: %r", thread["id"], exc)

    async def _run_resume(self, sandbox, thread: dict) -> None:
        """Run `.agents/resume` once after a paused sandbox resumes (§3).

        Also restores the session before ensure_ready recreates it: once
        ensure_ready has seen a session, it never looks at the backup again.
        """
        timeout = self.config.sandbox_setup_timeout_seconds
        cwd = session_cwd(thread)
        cmd = (
            "if test -f .agents/resume; then"
            f" timeout {timeout} bash .agents/resume > /tmp/ankacloud-resume.log 2>&1;"
            " else echo '(no .agents/resume; skipped)'; fi"
        )
        code, out, _err = await sandbox.run(cmd, timeout=timeout + 30, cwd=cwd)
        tail = out
        if code != 0:
            _c, tail, _e = await sandbox.run("tail -n 40 /tmp/ankacloud-resume.log", timeout=15)
        # A session the sandbox cannot see (first message after a restart or
        # a sandbox reconnect) is recreated by ensure_ready right after this
        # hook, so it must be put back here.
        tail = await self._restore_missing_session(sandbox, thread, note=tail or "")
        tail = await self._warn_if_session_empty(sandbox, thread, tail)
        await self._setup_event(thread["id"], "resume", ok=code == 0, exit_code=code,
                                log_tail=tail)
        if code != 0:
            logger.warning(".agents/resume exited %s for %s", code, thread["id"])

    async def _restore_missing_session(self, sandbox, thread: dict, *, note: str) -> str:
        """Put the control plane's session backup back when the sandbox lost it.

        A recreated sandbox has no ``sessions/<id>.json``, and
        ``_ensure_session`` only restores a backup while creating a session it
        cannot see yet. Doing the restore here, before ``ensure_ready``
        re-creates the session, keeps the conversation instead of silently
        starting the thread over. Returns the setup note with the outcome.
        """
        session_file = SESSION_FILE.format(session_id=thread["id"])
        if await self._session_file_present(sandbox, session_file):
            return note
        backup = thread.get("session_backup")
        if backup:
            if _snapshot_dict(backup) is None:
                await self._discard_corrupt_backup(thread)
                return f"{note}\n(stored session backup is corrupt and was discarded; restore skipped)"
            try:
                await sandbox.files_write(session_file, backup)
            except Exception as exc:
                logger.warning("session restore for %s failed: %r", thread["id"], exc)
                return note
            logger.info("restored the session backup of %s into its sandbox", thread["id"])
            return f"{note}\n(restored the control plane's session backup)"
        return note

    async def _discard_corrupt_backup(self, thread: dict) -> None:
        """Drop a stored backup that is not valid JSON instead of retrying it.

        A truncated or otherwise corrupt snapshot can never restore a session;
        leaving it in the row makes every turn retry the same broken restore.
        """
        logger.warning("session %s: stored session backup is corrupt and was discarded; "
                       "restore skipped", thread["id"])
        await self._update(thread, session_backup=None)

    @staticmethod
    async def _session_file_present(sandbox, session_file: str) -> bool:
        """A missing file raises; an empty read is E2B's answer for a 404."""
        try:
            return bool(await sandbox.files_read(session_file))
        except Exception:
            return False

    async def _warn_if_session_empty(self, sandbox, thread: dict, note: str) -> str:
        """Surface a session whose conversation the sandbox no longer has.

        ``sessions/<id>.json`` is the only local copy and it is written at turn
        end, so a sandbox paused mid-turn (or reset) comes back without it.
        The control plane's backup is the other copy and
        ``_restore_missing_session`` already put it back when it existed; when
        neither side has one the next message starts a new conversation, which
        is indistinguishable from a fresh one unless the thread says so.
        """
        session_file = SESSION_FILE.format(session_id=thread["id"])
        if await self._session_file_present(sandbox, session_file):
            return note
        logger.warning("session %s is gone from sandbox %s and no backup exists; "
                       "the next turn starts a new conversation",
                       thread["id"], thread.get("sandbox_id"))
        return f"{note}\n(session file missing and no backup; the conversation starts over)"

    async def _connect_or_lose(self, thread: dict):
        try:
            provider = self.provider_for(thread)
            sandbox = await provider.connect(thread["sandbox_id"], timeout=60)
            await sandbox.wait_ready(timeout=30)
            return sandbox
        except Exception as exc:
            logger.warning("sandbox %s lost (%r); will recreate", thread["sandbox_id"], exc)
            await self._update(thread, sandbox_state="killed", sandbox_id=None, sandbox_api_key=None,
                               agent_url=None)
            return None

    async def _update(self, thread: dict, **fields) -> None:
        # A thread the caller loaded before its sandbox was lost still says
        # "running"; the profile push below must see the truth.
        thread.update(fields)
        if self.store is not None:
            await asyncio.to_thread(self.store.update_thread, thread["id"], **fields)

    async def _create(self, thread: dict):
        from .memory.profile import CONFIG_TOML_PATH, push_profile

        project = None
        if thread.get("project_id") and self.store is not None:
            project = await asyncio.to_thread(self.store.get_project, thread["project_id"])
        if project is None and thread.get("project_id"):
            logger.warning("project %s not found for thread %s", thread["project_id"], thread["id"])

        # LLM provider: the thread's own selection (a whole provider row) ->
        # project default -> global default -> env (None), with an optional
        # per-thread effort override applied on top.
        provider = None
        if self.store is not None:
            provider = await asyncio.to_thread(resolve_provider, self.store, project)
        provider = self.thread_llm_provider(provider, thread)
        envs = self.config.sandbox_envs(provider)
        api_key = envs["ANKA_API_KEY"]

        # Sandbox image: project -> provider default. Only a thread bound to a
        # project uses the project's value, so a thread with just a repo_url
        # keeps the provider's template exactly as before. The machine size is
        # not decided here: only a provider with ``sizing`` takes it per
        # create, and for E2B it is fixed by the template's build.
        template: str | None = None
        if project is not None:
            # The project's template wins over threads.template. A thread's
            # template comes from an ad-hoc per-thread request (the home
            # agent's create_thread tool, POST /api/threads), while the
            # project's is the operator's deliberate statement about which
            # image can build that repo (.agents/setup, toolchains). The
            # project is the longer-lived, shared setting and is the one a
            # thread is expected to be able to reproduce from, so it is not
            # silently overridden by whoever created the thread. Set the
            # template on the project to change it for its threads.
            if thread.get("template") and thread["template"] != project.get("template"):
                logger.info("thread %s template %r ignored: project %s sets %r",
                            thread["id"], thread["template"], project["name"],
                            project.get("template"))
            template = project.get("template") or None

        # Which runtime this sandbox runs on: project -> global default ->
        # environment. Its capabilities decide how the token below is injected.
        sandbox_provider = self.provider_for(thread, project)
        provider_row = (self.providers.resolve(project) if self.providers is not None
                        else {"id": None, "name": "environment (E2B_API_KEY)", "kind": sandbox_provider.kind})
        sized = sandbox_provider.supports("sizing")
        vcpu: int | None = None
        ram_mb: int | None = None
        # A provider without ``sizing`` fixes the machine size when its image is
        # built, so a project's vcpu/ram_mb cannot be applied. Name the numbers
        # that are being dropped instead of discarding them silently: a stored
        # size the sandbox never has reads as a setting that works.
        ignored_size = ""
        if sized:
            # Project -> provider -> SANDBOX_VCPU / SANDBOX_RAM_MB. Only a
            # provider that can size a sandbox per create gets these; asking
            # E2B would record a number the sandbox never has.
            vcpu = (project or {}).get("vcpu") or None
            ram_mb = (project or {}).get("ram_mb") or None
            if vcpu is None or ram_mb is None:
                default_vcpu, default_ram = (
                    self.providers.size_default(provider_row) if self.providers is not None
                    else (self.config.sandbox_vcpu, self.config.sandbox_ram_mb)
                )
                vcpu = vcpu if vcpu is not None else default_vcpu
                ram_mb = ram_mb if ram_mb is not None else default_ram
        elif project is not None:
            wanted = {k: project.get(k) for k in ("vcpu", "ram_mb") if project.get(k)}
            if wanted:
                ignored_size = " ".join(f"{k}={v}" for k, v in wanted.items())
                logger.warning(
                    "thread %s: project %s %s ignored: sandbox provider %s (%s) sizes at "
                    "template build", thread["id"], project["name"], ignored_size,
                    provider_row["name"], provider_row["kind"],
                )

        # 1. token: credential -> per-thread secrets + network rules (§4.1),
        # or as an environment variable on a provider without network rules.
        network = None
        secret_prefix = None
        identity = None
        # E2B Secrets belong to the E2B backend this sandbox runs on; a
        # non-E2B provider has no channel (None) and is skipped below.
        channel = self._channel_for(thread, sandbox_provider)
        thread["github_secret"] = None  # secrets are per sandbox, never carried over
        if project is not None:
            envs.update({k: str(v) for k, v in (project.get("env") or {}).items()})
            envs["ANKACLOUD_THREAD_ID"] = thread["id"]
            envs["ANKACLOUD_PROJECT"] = project["name"]
            if self.credentials is not None:
                try:
                    tok = await self.credentials.token_for(project)
                except GitHubAuthRequired:
                    logger.warning("github user token needs re-authorization")
                    tok = None
                    await self._setup_event(thread["id"], "github", ok=False, exit_code=None,
                                            log_tail="GitHub authorization expired — "
                                                     "reconnect GitHub from the web UI")
                except Exception as exc:
                    logger.warning("token_for(%s) failed: %r", project["name"], exc)
                    tok = None
                if tok and not sandbox_provider.supports("network_rules"):
                    # The sandbox holds the token itself: no provider-side
                    # substitution exists, so it is as exposed as the agent's
                    # own environment. Say so instead of implying otherwise.
                    envs["GH_TOKEN"] = tok.value
                    identity = tok
                    await self._setup_event(
                        thread["id"], "github", ok=True, exit_code=0,
                        log_tail=(f"login={tok.login}" if tok.login else "")
                        + f"\n{sandbox_provider.kind} has no network credential injection: "
                          "GH_TOKEN is set in the sandbox environment")
                elif tok and channel is not None:
                    try:
                        prefix = await channel.ensure(thread["id"], tok.value)
                    except Exception as exc:
                        logger.warning("secret channel failed: %r", exc)
                        await self._setup_event(thread["id"], "github", ok=False, exit_code=1,
                                                log_tail=f"secret channel error: {exc!r}")
                    else:
                        await self._update(thread, github_secret=prefix)
                        secret_prefix = prefix
                        network = channel.rules(prefix)
                        envs["GH_TOKEN"] = "ankacloud-placeholder"
                        identity = tok
                        await self._setup_event(thread["id"], "github", ok=True, exit_code=0,
                                                log_tail=f"login={tok.login}" if tok.login else "")
                elif tok:
                    # E2B Secrets are E2B's: a sandbox on another runtime has
                    # nothing to write them to, and no network-rule proxy to
                    # attach them to. The token stays on the control plane.
                    logger.info("thread %s: GitHub secrets not injected, sandbox provider %s "
                                "(%s) is not E2B", thread["id"], provider_row["name"],
                                provider_row["kind"])
                    await self._setup_event(
                        thread["id"], "github", ok=False, exit_code=None,
                        log_tail=f"sandbox provider {provider_row['name']} ({provider_row['kind']}) "
                                 "is not E2B: GitHub secrets were not injected, so clone/push of "
                                 "private repos will fail inside this sandbox")
                else:
                    await self._setup_event(thread["id"], "github", ok=False, exit_code=None,
                                            log_tail="no GitHub credentials on the control plane "
                                                     "(set GITHUB_TOKEN in the control-plane env) — "
                                                     "private repos will fail to clone")

        # Where the sandbox reaches this control plane. It can depend on the
        # sandbox's own host (a loopback ANKACLOUD_PUBLIC_URL is the sandbox
        # itself), so it is resolved after creation, before anka serve starts.
        sandbox = None
        try:
            # Give a bootstrapped runtime its server credential before its
            # first process starts; the final config below fills in the
            # sandbox-dependent memory URL.
            thread["sandbox_api_key"] = api_key
            initial_config_toml = self._sandbox_config_toml(thread, provider)
            if not sandbox_provider.supports("templates"):
                if template:
                    logger.info("thread %s template %r ignored: %s cannot start from a "
                                "custom image", thread["id"], template, sandbox_provider.kind)
                template = None
            sandbox = await sandbox_provider.create(
                envs=envs, timeout=self.sandbox_timeout_seconds,
                # A project with a template overrides the provider's; without
                # one the provider's configured default applies.
                template=template, network=network, config_toml=initial_config_toml,
                vcpu=vcpu, ram_mb=ram_mb, bootstrap=self._bootstrap_for(sandbox_provider),
            )
            config_toml = self._sandbox_config_toml(thread, provider, sandbox)
            # A bootstrapped sandbox already got a config before anka serve
            # started; replace it before the turn uses memory. A self-starting
            # template's server is already up, so it gets the real one now.
            if not getattr(sandbox, "used_bootstrap", False):
                await sandbox.files_write(CONFIG_TOML_PATH, config_toml)
        except Exception:
            if secret_prefix:
                # Secrets are already live but no sandbox ever received them —
                # clean them up instead of leaving orphans behind.
                await self._destroy_secrets(thread)
            raise
        replacing = thread.get("sandbox_state") == "killed"
        await self._update(
            thread, sandbox_id=sandbox.sandbox_id, sandbox_api_key=api_key,
            sandbox_state="running", sandbox_provider_id=provider_row["id"], agent_url=None
        )
        # Recorded so the Web UI shows which image the sandbox was created
        # with. Published only after the thread has its sandbox_id: the thread
        # view drops setup events that precede it. The template the provider
        # fell back to is only on the handle, so ask it instead of reporting
        # "(provider default)" for a provider default that was in fact used.
        if sized:
            size = f"vcpu={vcpu} ram_mb={ram_mb}"
        else:
            size = "size=(from the template's build)"
            if ignored_size:
                size += f" ignored {ignored_size}"
        created_from = getattr(sandbox, "template", None) or template
        await self._setup_event(
            thread["id"], "sandbox", ok=True, exit_code=None,
            log_tail=(f"sandbox_id={sandbox.sandbox_id} "
                      f"provider={provider_row['name']} ({provider_row['kind']}) "
                      f"template={created_from or '(provider default)'} {size} "
                      f"bootstrap={bool(getattr(sandbox, 'used_bootstrap', False))}"),
        )
        # A thread whose previous sandbox was lost lands here too: this is a
        # creation, so it gets the current profile and nothing from before.
        # Skills are pushed per binding, not wholesale: a sandbox that cannot
        # see a skill cannot discover or auto-trigger it, which is what makes
        # the binding real rather than a prefix-only hint (§5.6).
        await push_profile(sandbox, self.config, config_toml, replace=replacing,
                           skills=self._live_skills(thread)[0])

        if project is not None or thread.get("repo_url"):
            # §5 git identity + trailer hook
            name = self.config.git_author_name or (identity.name if identity else "")
            email = self.config.git_author_email or (identity.email if identity else "")
            from .github.gitconfig import install as install_gitconfig

            try:
                await install_gitconfig(
                    sandbox, name=name or None, email=email or None,
                    thread_url=thread_url(self.config, thread["id"]),
                )
                await self._setup_event(thread["id"], "gitconfig", ok=True, exit_code=0)
            except Exception as exc:
                logger.warning("gitconfig install failed: %r", exc)
                await self._setup_event(thread["id"], "gitconfig", ok=False, exit_code=1,
                                        log_tail=repr(exc))
            await self._bootstrap_repo(sandbox, thread, project)
        return sandbox, api_key

    async def _bootstrap_repo(self, sandbox, thread: dict, project: dict | None) -> None:
        """Clone the repo, create the work branch, run .agents/setup (§3 4–5).

        Failures are recorded as sandbox.setup events but never raised: the
        agent can still work and read /tmp/ankacloud-setup.log itself.
        """
        repo_url = project["repo_url"] if project else thread.get("repo_url")
        if not repo_url:
            return
        branch = thread.get("branch")
        default_branch = project["default_branch"] if project else None
        clone = ["GIT_TERMINAL_PROMPT=0", "git", "clone", "--single-branch", "--depth", "50"]
        if default_branch:
            clone += ["--branch", shlex.quote(default_branch)]
        clone += [shlex.quote(repo_url), REPO_DIR]
        cmd = " ".join(clone)
        if branch:
            cmd += f" && git -C {shlex.quote(REPO_DIR)} switch -c {shlex.quote(branch)}"
        code, out, err = await sandbox.run(cmd, timeout=300)
        await self._setup_event(thread["id"], "clone", ok=code == 0, exit_code=code,
                                log_tail=(out + err))
        if code != 0:
            logger.warning("repo clone failed for %s: %s", thread["id"], err[:300])
            return

        setup_timeout = self.config.sandbox_setup_timeout_seconds
        setup_cmd = (
            f"if test -x .agents/setup; then timeout {setup_timeout} bash .agents/setup"
            " > /tmp/ankacloud-setup.log 2>&1;"
            " else echo '(no .agents/setup; skipped)' | tee /tmp/ankacloud-setup.log; fi"
        )
        code, out, _err = await sandbox.run(setup_cmd, timeout=setup_timeout + 30, cwd=REPO_DIR)
        tail = ""
        if code != 0:
            _c, tail, _e = await sandbox.run("tail -n 40 /tmp/ankacloud-setup.log", timeout=15)
        elif "skipped" in out:
            tail = out
        await self._setup_event(thread["id"], "setup", ok=code == 0, exit_code=code, log_tail=tail)
        if code != 0:
            logger.warning(".agents/setup exited %s for %s", code, thread["id"])

    async def _setup_event(self, thread_id: str, step: str, *, ok: bool,
                           exit_code: int | None, log_tail: str = "",
                           event_type: str = "sandbox.setup") -> None:
        if self.events is None:
            return
        try:
            await self.events.publish(
                thread_id=thread_id, turn_id=None, type=event_type,
                payload={
                    "step": step,
                    "ok": bool(ok),
                    "exit_code": exit_code,
                    "log_tail": (log_tail or "").strip()[-2000:],
                },
            )
        except Exception:
            logger.warning("publish sandbox.setup failed", exc_info=True)

    async def _ensure_session(self, sandbox, thread: dict, api_key: str, *, restore: bool) -> None:
        session_id = thread["id"]
        headers = _agent_headers(sandbox, api_key)
        async with AnkaloopClient.remote(sandbox.agent_url, api_key=api_key, headers=headers) as client:
            try:
                await client.get_session(session_id)
                return
            except SessionNotFoundError:
                pass
            if restore:
                backup = thread.get("session_backup")
                if backup and _snapshot_dict(backup) is None:
                    await self._discard_corrupt_backup(thread)
                elif backup and await self._backup_newer_than_disk(sandbox, session_id, backup):
                    try:
                        await sandbox.files_write(
                            SESSION_FILE.format(session_id=session_id), backup
                        )
                    except Exception:
                        logger.warning("session restore write failed", exc_info=True)
            cwd = session_cwd(thread)
            if cwd != "/home/user":
                # A failed clone leaves the repo dir missing; a session created
                # in it would break every bash tool call (FileNotFoundError).
                code, _, _ = await sandbox.run(f"test -d {shlex.quote(cwd)}", timeout=15)
                if code != 0:
                    logger.warning("repo dir %s missing for %s; session falls back to /home/user",
                                   cwd, thread["id"])
                    cwd = "/home/user"
            await client.create_session(session_id=session_id, cwd=cwd)

    @staticmethod
    async def _backup_newer_than_disk(sandbox, session_id: str, backup: str) -> bool:
        """True when the backup should be written over the sandbox's session file.

        A stale backup must never clobber a newer on-disk snapshot: the disk
        may hold turns committed after the backup was captured (e.g. the
        sandbox kept serving while the control plane was down). A missing or
        unreadable disk file — the normal lost-sandbox recovery case — means
        the backup should be restored.
        """
        if _snapshot_dict(backup) is None:
            return False
        try:
            disk = await sandbox.files_read(SESSION_FILE.format(session_id=session_id))
        except Exception:
            return True
        backup_rev = _snapshot_revision(backup)
        disk_rev = _snapshot_revision(disk)
        if disk_rev is None:
            return True
        if backup_rev is None:
            return False
        return backup_rev >= disk_rev

    # -- turns -------------------------------------------------------------

    def _live_skills(self, thread: dict) -> tuple[list[str], list[str]]:
        """The skills this turn should carry: (applied, missing).

        A thread with an explicit binding gets exactly that binding, minus
        names that no longer exist on the control plane (docs/SKILLS.md §7).
        An unbound thread falls back to every skill, but only while the
        catalog is small enough to fit the prompt prefix (§5.6); above that
        the turn carries no skills until the thread is bound, because a list
        too long to fit is worse than an honest empty one. The same set goes
        into the sandbox's profile (§5.6), so a skill the agent can discover
        is always one the turn names.

        Deleting a skill does not rewrite other threads' bindings, so a stale
        name is skipped rather than injected; ``prompt()`` records the skip as
        a ``thread.skills`` event.
        """
        from .skills import SkillService, mounted_names

        available = SkillService(self.config.config_dir).usable_names()
        bound = [n for n in (thread.get("skills") or []) if n]
        mounted = mounted_names(available, bound, self.config.skills_default_bind_max)
        if not bound:
            return mounted, []
        return mounted, [n for n in bound if n not in set(mounted)]

    async def prepare_attachments(self, thread: dict, attachments: list[dict]) -> dict[str, str]:
        """Write a message's attached images into the sandbox before prompting.

        Returns attachment id -> absolute path. Files live in their own
        directory (never inside a repo checkout) and are prefixed with the
        attachment id, so two files named screenshot.png never collide.
        """
        if not attachments:
            return {}
        if self.store is None:
            raise RuntimeError("attachments require a store")
        sandbox, _api_key = await self.ensure_ready(thread)
        paths: dict[str, str] = {}
        for attachment in attachments:
            full = self.store.get_attachment(attachment["id"])
            if full is None:
                continue
            name = sanitize_filename(attachment.get("name") or full["name"], full["mime"])
            path = f"{SANDBOX_ATTACHMENT_DIR}/{full['id']}-{name}"
            await sandbox.files_write(path, full["data"])
            paths[full["id"]] = path
        return paths

    async def prompt(self, thread: dict, text: str):
        """Run one turn; yields raw NDJSON frames as dicts."""
        sandbox, api_key = await self.ensure_ready(thread)
        live, missing = self._live_skills(thread)
        if missing:
            # Own event type: the UI must show this as a note, not as a chat
            # message (only sandbox.setup is rendered as a setup row).
            await self._setup_event(thread["id"], "skills", ok=False, exit_code=None,
                                    log_tail=f"skill(s) not found on the control plane, "
                                             f"not applied: {', '.join(missing)}",
                                    event_type="thread.skills")
        text = with_thread_skills(text, live)
        headers = _agent_headers(sandbox, api_key)
        session_id = thread["id"]
        async with AnkaloopClient.remote(sandbox.agent_url, api_key=api_key, headers=headers, stream_timeout=STREAM_TIMEOUT) as client:
            session = await client.get_session(session_id)
            async for chunk in session.prompt_stream(text):
                frame = dict(chunk.metadata or {})
                if chunk.content and "content" not in frame:
                    frame["content"] = chunk.content
                yield frame

    async def cancel(self, thread: dict, *, force: bool = False) -> None:
        sandbox, api_key = await self.ensure_ready(thread)
        headers = _agent_headers(sandbox, api_key)
        async with AnkaloopClient.remote(sandbox.agent_url, api_key=api_key, headers=headers) as client:
            session = await client.get_session(thread["id"])
            await session.cancel(force=force)

    async def steer(self, thread: dict, text: str) -> bool:
        """Add an instruction to the thread's running turn (ankaloop steer).

        Contract (ankaloop server): ``POST /api/v1/sessions/{id}/steer`` with
        ``{"content": ...}`` returns ``{"accepted": bool}``; a 404 without a
        ``SESSION_NOT_FOUND`` code means the sandbox's ankaloop predates the
        route. The turn keeps running; the sandbox appends the instruction as
        a user message at the next LLM request boundary. Never creates a
        sandbox: steering only applies to a turn that is already running.
        """
        self._refresh_sandbox_fields(thread)
        api_key = thread.get("sandbox_api_key") or ""
        sandbox = None
        if thread.get("sandbox_id") and thread.get("sandbox_state") in ("running", "paused"):
            sandbox = await self._connect_or_lose(thread)
        if sandbox is None:
            raise SteerUnavailable("sandbox is not running")
        await self._ensure_agent_url(sandbox, thread, reused=True)
        headers = _agent_headers(sandbox, api_key, authorization=True)
        url = f"{sandbox.agent_url}/api/v1/sessions/{thread['id']}/steer"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json={"content": text}, headers=headers)
        except Exception as exc:
            raise SteerUnavailable(f"sandbox unreachable: {exc}") from exc
        if resp.status_code == 404:
            detail = _error_detail(resp)
            if isinstance(detail, dict) and detail.get("code") == "SESSION_NOT_FOUND":
                raise SteerUnavailable("session not found in sandbox")
            # FastAPI's unknown-route 404: this sandbox's ankaloop predates steer.
            raise SteerUnsupported("sandbox ankaloop does not support steering")
        if resp.status_code == 400:
            detail = _error_detail(resp)
            message = detail.get("error") if isinstance(detail, dict) else detail
            raise ValueError(message or "steer message rejected")
        if resp.status_code >= 400:
            raise SteerUnavailable(f"sandbox steering failed (HTTP {resp.status_code})")
        return bool(resp.json().get("accepted"))

    async def recover_turn(self, thread: dict, turn_id: str, *,
                           allow_create: bool = True) -> dict | None:
        """Poll a turn after a dropped stream; returns None if unknown.

        With ``allow_create=False`` (the interrupted-turn sweep) a lost
        sandbox is reported as None instead of being recreated just to poll
        a turn that can no longer be observed.
        """
        if allow_create:
            sandbox, api_key = await self.ensure_ready(thread)
        else:
            api_key = thread.get("sandbox_api_key") or ""
            sandbox = None
            if thread.get("sandbox_id") and thread.get("sandbox_state") in ("running", "paused"):
                sandbox = await self._connect_or_lose(thread)
            if sandbox is None:
                return None
            await self._ensure_agent_url(sandbox, thread, reused=True)
        headers = _agent_headers(sandbox, api_key, authorization=True)
        url = f"{sandbox.agent_url}/api/v1/sessions/{thread['id']}/turns/{turn_id}"
        # Transport errors propagate to the caller: they are transient and the
        # recovery loop retries them until its deadline, then reports the real
        # error text instead of only the generic window message.
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise SandboxHTTPError(resp.status_code, resp.text)
        return resp.json()

    async def timeline(self, thread: dict, *, limit: int = 1000) -> list[dict]:
        """Fetch the sandbox's durable session timeline (metadata-only events).

        ankaloop persists tool.call_start/call_complete metadata (tool_id,
        success, duration_ms, result_length) in the session timeline even when
        no prompt stream is attached, so it can backfill tool events that were
        lost with a dropped stream. Best effort: returns [] when the sandbox
        cannot be reached instead of failing a recovery that already succeeded.
        """
        if not thread.get("sandbox_id"):
            return []
        try:
            provider = self.provider_for(thread)
            sandbox = await provider.connect(thread["sandbox_id"], timeout=60)
            await self._ensure_agent_url(sandbox, thread)
            await sandbox.wait_ready(timeout=30)
        except Exception as exc:
            logger.warning("timeline fetch: sandbox %s unreachable (%r)", thread["sandbox_id"], exc)
            return []
        headers = _agent_headers(sandbox, thread.get("sandbox_api_key") or "",
                                 authorization=True)
        url = f"{sandbox.agent_url}/api/v1/sessions/{thread['id']}/timeline?limit={limit}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(url, headers=headers)
        except Exception as exc:
            logger.warning("timeline fetch failed for %s: %r", thread["id"], exc)
            return []
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        return resp.json().get("events", [])

    async def backup_session(self, thread: dict) -> str | None:
        """Copy the sandbox-local session snapshot into the control plane DB.

        Reads through the files API: InstaBox's exec API caps stdout at 1 MiB,
        which silently truncated larger snapshots when read with ``cat``.
        """
        if not thread.get("sandbox_id"):
            return None
        try:
            sandbox = await self.provider_for(thread).connect(thread["sandbox_id"], timeout=60)
        except Exception:
            return None
        session_file = SESSION_FILE.format(session_id=thread["id"])
        try:
            raw = await sandbox.files_read(session_file)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("session backup read failed for %s: %r", thread["id"], exc)
            return None
        data = raw.strip() if isinstance(raw, str) else ""
        if _snapshot_dict(data) is None:
            logger.warning(
                "session backup for %s is not a valid JSON snapshot; keeping the existing backup",
                thread["id"],
            )
            return None
        await self._update(thread, session_backup=data)
        return data

    async def can_pause(self, thread: dict) -> bool:
        """Whether the thread's provider can park its sandbox instead of killing it."""
        return self.provider_for(thread).supports("pause")

    async def pause(self, thread: dict) -> None:
        if not thread.get("sandbox_id"):
            return
        # _connect_or_lose marks the thread killed when the sandbox is gone,
        # so a lost sandbox does not fail pause() on every reconciler tick.
        sandbox = await self._connect_or_lose(thread)
        if sandbox is None:
            return
        try:
            await sandbox.pause()
            await self._update(thread, sandbox_state="paused")
        except Exception as exc:
            logger.warning("pause %s failed: %r", thread["sandbox_id"], exc)

    async def extend_timeout(self, thread: dict) -> None:
        """Push the sandbox's expiry out (no connect needed)."""
        if not thread.get("sandbox_id"):
            return
        await self.provider_for(thread).set_timeout(
            thread["sandbox_id"], timeout=self.sandbox_timeout_seconds
        )

    async def kill_id(self, thread: dict) -> None:
        """Kill without connecting — the only way to drop a paused sandbox
        without first resuming (and paying for) it."""
        if thread.get("sandbox_id"):
            try:
                await self.provider_for(thread).kill_id(thread["sandbox_id"])
            except Exception as exc:
                logger.warning("kill_id %s failed: %r", thread["sandbox_id"], exc)
            await self._update(thread, sandbox_state="killed", sandbox_id=None, sandbox_api_key=None,
                               agent_url=None)
        # A lost/expired sandbox may have been cleared from the thread while
        # its provider-side secrets are still live — destroy them unconditionally.
        await self._destroy_secrets(thread)

    async def kill(self, thread: dict) -> None:
        if thread.get("sandbox_id"):
            try:
                sandbox = await self.provider_for(thread).connect(thread["sandbox_id"], timeout=60)
                await sandbox.kill()
            except Exception:
                pass
            await self._update(thread, sandbox_state="killed", agent_url=None)
        await self._destroy_secrets(thread)

    async def _destroy_secrets(self, thread: dict) -> None:
        """Drop the thread's GitHub secrets once its sandbox is gone."""
        prefix = thread.get("github_secret")
        if not prefix:
            return
        channel = self._channel_for(thread)
        if channel is None:
            # The provider row is gone or not E2B: the secrets were written to
            # an E2B backend we can no longer name, so only the record is
            # cleared (a provider without network rules never had any).
            logger.info("thread %s: no E2B channel for its sandbox provider; dropping the "
                        "github_secret record only", thread["id"])
            await self._update(thread, github_secret=None)
            return
        try:
            await channel.destroy(prefix)
        except Exception:
            logger.warning("secret destroy failed for %s", thread["id"], exc_info=True)
        await self._update(thread, github_secret=None)


def _expand(path: str) -> str:
    return path.replace("~", "$HOME") if path.startswith("~") else path