"""AgentRunner._create for project threads (docs/PROJECTS.md §9.1 step 5)."""

import json
import pathlib

import pytest

import ankacloud.runner as runner_mod
from ankaloop.client import SessionNotFoundError
from conftest import FakeProvider, FakeProviderService, FakeSandbox

from ankacloud.events import EventBus
from ankacloud.github.credentials import Token
from ankacloud.runner import AgentRunner, session_cwd, thread_url
from ankacloud.threads import work_branch

REPO_DIR = "/home/user/workspace/repo"


class FakeCredentials:
    def __init__(self, token=None):
        self.token = token
        self.calls = []

    async def token_for(self, project):
        self.calls.append(project)
        return self.token


class FakeChannel:
    def __init__(self):
        self.ensured = []
        self.destroyed = []

    async def ensure(self, thread_id, token):
        self.ensured.append((thread_id, token))
        return f"ankacloud-gh-{thread_id}"

    def rules(self, prefix):
        # Same shape the real E2BSecretsChannel returns: the e2b SDK expects
        # per-host rules nested under network["rules"] — a bare mapping is
        # silently dropped from the create request.
        return {
            "rules": {
                "github.com": [{"transform": {"headers": {"Authorization": f"Basic {prefix}"}}}],
                "api.github.com": [{"transform": {"headers": {"Authorization": f"Bearer {prefix}"}}}],
            },
        }

    async def destroy(self, prefix):
        self.destroyed.append(prefix)


def make_runner(config, store, *, credentials=None, channel=None, bus=None):
    return AgentRunner(config, FakeProviderService(), store=store, events=bus,
                       credentials=credentials, channel=channel)


def seed_project(store, **over):
    fields = dict(name="ankacloud", repo_url="https://github.com/o/r",
                  env={"OR_MODEL": "proj-model"}, project_id="p-1")
    fields.update(over)
    return store.create_project(**fields)


def make_thread(store, project_id="p-1"):
    return store.create_thread(thread_id="t-1234abcd", title="Fix the Bug!", origin="web",
                               project_id=project_id,
                               branch=work_branch("t-1234abcd", "Fix the Bug!") if project_id else None)


async def test_create_with_project_and_token(config, store):
    seed_project(store)
    thread = make_thread(store)
    creds = FakeCredentials(Token(value="gh-tok", login="me", name="My Name", email="me@example.com"))
    channel = FakeChannel()
    bus = EventBus(store)
    runner = make_runner(config, store, credentials=creds, channel=channel, bus=bus)

    sandbox, _api_key = await runner._create(thread)

    # secrets ensured before sandbox creation, prefix recorded on the thread
    assert channel.ensured == [("t-1234abcd", "gh-tok")]
    assert thread["github_secret"] == "ankacloud-gh-t-1234abcd"

    p = runner.providers.provider
    rules = p.last_network["rules"]
    assert set(rules) >= {"github.com", "api.github.com"}
    assert p.last_envs["GH_TOKEN"] == "ankacloud-placeholder"
    assert p.last_envs["ANKACLOUD_THREAD_ID"] == "t-1234abcd"
    assert p.last_envs["ANKACLOUD_PROJECT"] == "ankacloud"
    # project env overrides the global default
    assert p.last_envs["OR_MODEL"] == "proj-model"

    # clone -> switch -> setup, in order, in the repo dir
    cmds = [c["cmd"] for c in sandbox.commands]
    clone_idx = next(i for i, c in enumerate(cmds) if "git clone" in c)
    assert "--branch main" in cmds[clone_idx]
    assert REPO_DIR in cmds[clone_idx]
    assert "switch -c anka/1234abcd-fix-the-bug" in cmds[clone_idx]
    setup_idx = next(i for i, c in enumerate(cmds) if ".agents/setup" in c)
    assert setup_idx > clone_idx
    assert sandbox.commands[setup_idx]["cwd"] == REPO_DIR

    # gitconfig + hook contents
    gitcfg = sandbox.files["/home/user/.gitconfig"]
    assert "My Name" in gitcfg and "me@example.com" in gitcfg
    hook = sandbox.files["/home/user/.config/ankacloud/githooks/prepare-commit-msg"]
    assert "Ankacloud-Thread:" in hook
    assert "Co-authored-by" not in hook  # commits are authored by the user (§4.2)

    # one sandbox.setup event per step, all ok (plus the "sandbox" row that
    # records which template/size the sandbox was created with)
    events = [e for e in store.get_events("t-1234abcd") if e["type"] == "sandbox.setup"]
    assert "template=" in _sandbox_step(store)["log_tail"]
    assert [(e["payload"]["step"], e["payload"]["ok"]) for e in events
            if e["payload"]["step"] != "sandbox"] == [
        ("github", True), ("gitconfig", True), ("clone", True), ("setup", True),
    ]


async def test_create_scopes_sandbox_memory_to_its_thread(config, store):
    config.public_url = "https://anka.example"
    config.memory_token = "mem-tok"
    thread = make_thread(store, project_id=None)
    sandbox, _ = await make_runner(config, store)._create(thread)
    toml = sandbox.files["/home/user/.config/ankaloop/config.toml"]
    assert 'url = "https://anka.example/api/memory/threads/t-1234abcd"' in toml
    assert config.thread_memory_token("t-1234abcd") in toml


async def test_create_rewrites_loopback_memory_url_for_the_sandbox(config, store):
    """A loopback ANKACLOUD_PUBLIC_URL (local-dev default) is the sandbox
    itself, not the control plane: the memory URL must use the sandbox's host.

    With the literal loopback URL every memory call from inside the sandbox
    failed to connect, and the client's outbox swallowed the writes.
    """
    config.public_url = "http://127.0.0.1:8000"
    config.memory_token = "mem-tok"
    thread = make_thread(store, project_id=None)
    runner = make_runner(config, store)
    sandbox, _ = await runner._create(thread)
    toml = sandbox.files["/home/user/.config/ankaloop/config.toml"]
    assert 'url = "https://8000-fake.example/api/memory/threads/t-1234abcd"' in toml
    # An explicit memory public URL is used verbatim.
    config._memory_public_url = "https://mem.example"
    sandbox, _ = await runner._create(store.get_thread("t-1234abcd"))
    assert 'url = "https://mem.example/api/memory/threads/t-1234abcd"' in sandbox.files["/home/user/.config/ankaloop/config.toml"]


async def test_initial_config_auth_does_not_preempt_final_memory_url(config, store):
    """The pre-bootstrap config carries auth, while the handle-derived memory URL is final."""
    import tomllib

    config.memory_token = "mem-tok"
    thread = make_thread(store, project_id=None)
    runner = make_runner(config, store)
    sandbox, _ = await runner._create(thread)
    initial = tomllib.loads(runner.providers.provider.last_config_toml)
    final = tomllib.loads(sandbox.files["/home/user/.config/ankaloop/config.toml"])

    assert initial["server"]["auth"] == final["server"]["auth"]
    assert final["server"]["auth"]["api_key"] == runner.providers.provider.last_envs["ANKA_API_KEY"]
    assert final["memory"]["url"] == "https://8000-fake.example/api/memory/threads/t-1234abcd"


async def test_create_without_token_public_clone(config, store):
    seed_project(store)
    thread = make_thread(store)
    channel = FakeChannel()
    runner = make_runner(config, store, credentials=FakeCredentials(None), channel=channel)

    sandbox, _ = await runner._create(thread)

    assert channel.ensured == []
    assert runner.providers.provider.last_network is None
    assert "GH_TOKEN" not in runner.providers.provider.last_envs
    assert thread["github_secret"] is None
    # clone still attempted (public repo), gitconfig has no [user] section
    gitcfg = sandbox.files["/home/user/.gitconfig"]
    assert "[user]" not in gitcfg and "[core]" in gitcfg


async def test_kill_destroys_github_secrets(config, store):
    seed_project(store)
    thread = make_thread(store)
    thread = store.get_thread(thread["id"])
    store.update_thread(thread["id"], sandbox_id="sbx-1", github_secret="ankacloud-gh-t-1234abcd")
    channel = FakeChannel()
    runner = make_runner(config, store, channel=channel)

    await runner.kill(store.get_thread(thread["id"]))

    assert channel.destroyed == ["ankacloud-gh-t-1234abcd"]
    assert store.get_thread(thread["id"])["github_secret"] is None


async def test_kill_without_sandbox_still_destroys_github_secrets(config, store):
    # A lost/expired sandbox gets its sandbox_id cleared while the E2B
    # secrets recorded on the thread are still live; archiving such a
    # thread must still destroy them.
    seed_project(store)
    thread = make_thread(store)
    store.update_thread(thread["id"], sandbox_id=None, github_secret="ankacloud-gh-t-1234abcd")
    channel = FakeChannel()
    runner = make_runner(config, store, channel=channel)

    await runner.kill(store.get_thread(thread["id"]))
    await runner.kill_id(store.get_thread(thread["id"]))

    assert channel.destroyed == ["ankacloud-gh-t-1234abcd"]
    assert store.get_thread(thread["id"])["github_secret"] is None


class FailingProvider(FakeProvider):
    """provider.create blows up after the secrets were already ensured."""

    async def create(self, **kwargs):
        raise RuntimeError("e2b down")


async def test_create_failure_destroys_github_secrets(config, store):
    seed_project(store)
    thread = make_thread(store)
    creds = FakeCredentials(Token(value="gh-tok"))
    channel = FakeChannel()
    runner = AgentRunner(config, FailingProvider(), store=store,
                         credentials=creds, channel=channel)

    try:
        await runner._create(thread)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected provider.create failure to propagate")

    assert channel.ensured == [("t-1234abcd", "gh-tok")]
    assert channel.destroyed == ["ankacloud-gh-t-1234abcd"]
    assert store.get_thread(thread["id"])["github_secret"] is None


def test_session_cwd_variants(store):
    assert session_cwd({}) == "/home/user"
    assert session_cwd({"repo_url": "https://github.com/o/r"}) == REPO_DIR
    assert session_cwd({"project_id": "p-1"}) == REPO_DIR


class _FakeAnkaloop:
    """Stands in for AnkaloopClient in _ensure_session; records create cwd."""
    created: list = []

    def __init__(self, *args, **kwargs) -> None: ...

    @classmethod
    def remote(cls, *args, **kwargs): return cls()

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    async def get_session(self, session_id): raise SessionNotFoundError(session_id)
    async def create_session(self, session_id, cwd): self.created.append((session_id, cwd))


class RepoMissingSandbox(FakeSandbox):
    async def run(self, cmd, *, timeout=60, cwd=None):
        if cmd.startswith("test -d"):
            return 1, "", ""
        return await super().run(cmd, timeout=timeout, cwd=cwd)


async def test_ensure_session_cwd_falls_back_when_repo_missing(config, store, monkeypatch):
    # A failed clone must not strand the session in a nonexistent dir (every
    # bash tool call dies with FileNotFoundError); fall back to /home/user.
    _FakeAnkaloop.created = []
    monkeypatch.setattr(runner_mod, "AnkaloopClient", _FakeAnkaloop)
    thread = make_thread(store)
    await make_runner(config, store)._ensure_session(RepoMissingSandbox(), thread, "key", restore=False)
    assert _FakeAnkaloop.created == [("t-1234abcd", "/home/user")]


async def test_ensure_session_keeps_repo_cwd_when_dir_exists(config, store, monkeypatch):
    _FakeAnkaloop.created = []
    monkeypatch.setattr(runner_mod, "AnkaloopClient", _FakeAnkaloop)
    thread = make_thread(store)
    await make_runner(config, store)._ensure_session(FakeSandbox(), thread, "key", restore=False)
    assert _FakeAnkaloop.created == [("t-1234abcd", REPO_DIR)]


def test_work_branch_slug():
    assert work_branch("t-12345678abcd", "Fix the Bug!") == "anka/12345678-fix-the-bug"
    assert work_branch("t-12345678abcd", "").endswith("-thread")


# -- _ensure_session backup restore ordering ------------------------------

SESSION_FILE = "/home/user/.config/ankaloop/sessions/t-1234abcd.json"


class _FoundAnkaloop(_FakeAnkaloop):
    async def get_session(self, session_id): return {"id": session_id}


def _snapshot(revision):
    import json
    return json.dumps({"session_id": "t-1234abcd", "revision": revision})


class _DiskSandbox(FakeSandbox):
    """FakeSandbox whose files dict is preloaded; files_read raises KeyError like the real provider for absent files."""

    def __init__(self, disk: str | None):
        super().__init__()
        if disk is not None:
            self.files[SESSION_FILE] = disk


def _ensure_kwargs(sandbox, thread, ankaloop_cls, monkeypatch):
    monkeypatch.setattr(runner_mod, "AnkaloopClient", ankaloop_cls)
    _FakeAnkaloop.created = []
    return sandbox, thread


async def test_ensure_session_live_session_never_restored(config, store, monkeypatch):
    # A live session must never be stomped by a stale backup.
    thread = make_thread(store)
    thread["session_backup"] = _snapshot(99)
    sandbox = _DiskSandbox(_snapshot(1))
    _ensure_kwargs(sandbox, thread, _FoundAnkaloop, monkeypatch)
    await make_runner(config, store)._ensure_session(sandbox, thread, "key", restore=True)
    assert SESSION_FILE not in sandbox.files or sandbox.files[SESSION_FILE] == _snapshot(1)


async def test_ensure_session_skips_restore_when_disk_newer(config, store, monkeypatch):
    # Disk advanced past the backup (sandbox kept serving while the control
    # plane was down): restoring would poison the session with an old revision.
    thread = make_thread(store)
    thread["session_backup"] = _snapshot(1)
    sandbox = _DiskSandbox(_snapshot(3))
    _ensure_kwargs(sandbox, thread, _FakeAnkaloop, monkeypatch)
    await make_runner(config, store)._ensure_session(sandbox, thread, "key", restore=True)
    assert sandbox.files[SESSION_FILE] == _snapshot(3)


async def test_ensure_session_restores_when_disk_missing(config, store, monkeypatch):
    thread = make_thread(store)
    thread["session_backup"] = _snapshot(3)
    sandbox = _DiskSandbox(None)
    _ensure_kwargs(sandbox, thread, _FakeAnkaloop, monkeypatch)
    await make_runner(config, store)._ensure_session(sandbox, thread, "key", restore=True)
    assert sandbox.files[SESSION_FILE] == _snapshot(3)


async def test_ensure_session_restores_stale_disk(config, store, monkeypatch):
    thread = make_thread(store)
    thread["session_backup"] = _snapshot(3)
    sandbox = _DiskSandbox(_snapshot(1))
    _ensure_kwargs(sandbox, thread, _FakeAnkaloop, monkeypatch)
    await make_runner(config, store)._ensure_session(sandbox, thread, "key", restore=True)
    assert sandbox.files[SESSION_FILE] == _snapshot(3)
    # and the session is (re)created so ankaloop reloads the snapshot
    assert _FakeAnkaloop.created == [("t-1234abcd", REPO_DIR)]


# -- backup_session read and snapshot validation --------------------------


class _CappedCatSandbox(FakeSandbox):
    """FakeSandbox whose exec output is capped at 1 MiB, like InstaBox."""

    async def run(self, cmd, *, timeout=60, cwd=None, envs=None):
        self.commands.append({"cmd": cmd, "cwd": cwd})
        if cmd.startswith("cat "):
            return 0, self.files.get(SESSION_FILE, "")[:1024 * 1024], ""
        return 0, "", ""


async def test_backup_session_reads_full_snapshot_through_the_files_api(config, store):
    """InstaBox's exec cap truncated large sessions; the files API does not."""
    full = json.dumps({"session_id": "t-1234abcd", "revision": 7,
                       "history": ["x" * (1024 * 1024 + 100)]})
    assert len(full) > 1024 * 1024
    thread = make_thread(store)
    store.update_thread(thread["id"], sandbox_id="sbx-1")
    runner = make_runner(config, store)
    sandbox = _CappedCatSandbox()
    sandbox.files[SESSION_FILE] = full
    runner.providers.provider.sandbox = sandbox

    stored = await runner.backup_session(store.get_thread(thread["id"]))

    assert stored == full
    assert store.get_thread(thread["id"])["session_backup"] == full
    assert not any("cat " in c["cmd"] for c in sandbox.commands)


@pytest.mark.parametrize("payload", [
    "",
    '{"session_id": "t-1234abcd", "revision": 5',
    '["not", "a", "dict"]',
])
async def test_backup_session_rejects_invalid_snapshot_without_clobbering_backup(
        config, store, caplog, payload):
    thread = make_thread(store)
    good = _snapshot(4)
    store.update_thread(thread["id"], sandbox_id="sbx-1", session_backup=good)
    runner = make_runner(config, store)
    sandbox = runner.providers.provider.sandbox
    sandbox.files[SESSION_FILE] = payload

    with caplog.at_level("WARNING", logger="ankacloud.runner"):
        stored = await runner.backup_session(store.get_thread(thread["id"]))

    assert stored is None
    assert store.get_thread(thread["id"])["session_backup"] == good
    assert "not a valid JSON snapshot" in caplog.text


@pytest.mark.parametrize("error", [FileNotFoundError, RuntimeError])
async def test_backup_session_read_errors_leave_the_backup_alone(config, store, error):
    class _UnreadableSandbox(FakeSandbox):
        async def files_read(self, path):
            raise error("unreadable")

    thread = make_thread(store)
    good = _snapshot(4)
    store.update_thread(thread["id"], sandbox_id="sbx-1", session_backup=good)
    runner = make_runner(config, store)
    runner.providers.provider.sandbox = _UnreadableSandbox()

    assert await runner.backup_session(store.get_thread(thread["id"])) is None
    assert store.get_thread(thread["id"])["session_backup"] == good


async def test_ensure_session_skips_and_discards_corrupt_stored_backup(
        config, store, monkeypatch, caplog):
    thread = make_thread(store)
    corrupt = _snapshot(3)[:-4]
    thread["session_backup"] = corrupt
    store.update_thread(thread["id"], session_backup=corrupt)
    sandbox = _DiskSandbox(None)
    _ensure_kwargs(sandbox, thread, _FakeAnkaloop, monkeypatch)
    runner = make_runner(config, store)

    assert not await runner._backup_newer_than_disk(sandbox, thread["id"], corrupt)
    with caplog.at_level("WARNING", logger="ankacloud.runner"):
        await runner._ensure_session(sandbox, thread, "key", restore=True)

    assert SESSION_FILE not in sandbox.files
    assert store.get_thread(thread["id"])["session_backup"] is None
    assert _FakeAnkaloop.created == [("t-1234abcd", REPO_DIR)]
    assert "corrupt" in caplog.text


async def test_restore_missing_session_skips_and_discards_corrupt_backup(
        config, store, caplog):
    thread = make_thread(store)
    corrupt = _snapshot(3)[:-4]
    thread["session_backup"] = corrupt
    store.update_thread(thread["id"], session_backup=corrupt)
    runner = make_runner(config, store)
    sandbox = _DiskSandbox(None)

    with caplog.at_level("WARNING", logger="ankacloud.runner"):
        note = await runner._restore_missing_session(sandbox, thread, note="resume done")

    assert SESSION_FILE not in sandbox.files
    assert store.get_thread(thread["id"])["session_backup"] is None
    assert "corrupt" in note
    assert "corrupt" in caplog.text


async def test_restore_missing_session_restores_valid_backup(config, store):
    thread = make_thread(store)
    backup = '{"session_id": "t-1234abcd", "history": ["kept"]}'
    thread["session_backup"] = backup
    runner = make_runner(config, store)
    sandbox = _DiskSandbox(None)

    note = await runner._restore_missing_session(sandbox, thread, note="resume done")

    assert sandbox.files[SESSION_FILE] == backup
    assert "restored" in note


def test_thread_url(config):
    config.public_url = "https://anka.example"
    assert thread_url(config, "t-1") == "https://anka.example/#/threads/t-1"
    config.public_url = ""
    assert thread_url(config, "t-1") == "t-1"

async def test_create_resolves_provider_project_then_global_then_env(config, store):
    """Sandbox LLM settings: project default provider -> global default -> env."""
    import tomllib

    from ankaloop.config import _decode_chat

    def add(pid, model, **over):
        row = {"model": model, "is_default": True,
               "context_window": over.pop("context_window", None),
               "output_limit": over.pop("output_limit", None),
               "reasoning_effort": over.pop("reasoning_effort", None)}
        fields = dict(name=pid, api_type="openai", base_url=f"https://{pid}.example/v1",
                      api_key=f"key-{pid}", is_default=False, provider_id=pid, models=[row])
        fields.update(over)
        return store.create_provider(**fields)

    async def create():
        runner = make_runner(config, store)
        sandbox, _ = await runner._create(store.get_thread("t-1234abcd"))
        p = runner.providers.provider
        toml = sandbox.files["/home/user/.config/ankaloop/config.toml"]
        initial = tomllib.loads(p.last_config_toml)
        final = tomllib.loads(toml)
        assert initial["server"]["auth"] == final["server"]["auth"]
        assert final["server"]["auth"] == {"enabled": True, "api_key": p.last_envs["ANKA_API_KEY"]}
        # It carries the provider key and the memory token: not world-readable.
        assert {"cmd": "chmod 600 /home/user/.config/ankaloop/config.toml", "cwd": None} in sandbox.commands
        return p.last_envs, _decode_chat(tomllib.loads(toml)["chat"])

    seed_project(store, env={})
    make_thread(store)
    add("pv-proj", "proj-model", api_type="anthropic", context_window=200000, output_limit=8000)

    # Nothing selected: env settings, exactly as before providers existed.
    envs, chat = await create()
    assert (chat.model, envs.get("OPENAI_API_KEY", "")) == (config.llm_model, config.llm_api_key)

    add("pv-global", "global-model", is_default=True)
    envs, chat = await create()
    assert (chat.model, chat.base_url, envs["OPENAI_API_KEY"]) == (
        "global-model", "https://pv-global.example/v1", "key-pv-global")

    store.update_project("p-1", default_provider_id="pv-proj")
    envs, chat = await create()
    assert (chat.api_type, chat.model, envs["OPENAI_API_KEY"], envs["ANKA_CHAT_MODEL"]) == (
        "anthropic", "proj-model", "key-pv-proj", "proj-model")
    assert (chat.model_config.context_window, chat.model_config.output_limit) == (200000, 8000)


async def test_create_applies_the_thread_model_and_effort(config, store):
    """A thread's model selection uses that whole row — the model, its limits
    and effort — not a model override that leaves sizing to the heuristics."""
    import tomllib

    from ankaloop.config import _decode_chat

    store.create_provider(name="global", api_type="openai", base_url="https://pv.example/v1",
                          api_key="key-global", is_default=True, provider_id="pv-global",
                          models=[{"model": "global-model", "is_default": True}])
    p_custom = store.create_provider(
        name="custom", api_type="anthropic", base_url="https://cu.example/v1",
        api_key="key-custom", is_default=False, provider_id="pv-custom",
        models=[{"model": "my-org/custom-model", "context_window": 128000,
                 "output_limit": 16000, "reasoning_effort": "medium", "is_default": True}])
    custom_mid = p_custom["models"][0]["id"]

    seq = {"n": 0}

    async def create(**llm):
        seq["n"] += 1
        tid = f"t-llm{seq['n']}"
        store.create_thread(thread_id=tid, title="t", origin="web", **llm)
        runner = make_runner(config, store)
        sandbox, _ = await runner._create(store.get_thread(tid))
        toml = sandbox.files["/home/user/.config/ankaloop/config.toml"]
        chat = _decode_chat(tomllib.loads(toml)["chat"])
        envs = runner.providers.provider.last_envs
        return chat, envs

    # Selected model: the whole row applies — custom model name, its limits
    # (the heuristics would guess this one wrong), its effort, its key.
    chat, envs = await create(llm_model_id=custom_mid)
    assert (chat.model, chat.api_type, chat.base_url) == (
        "my-org/custom-model", "anthropic", "https://cu.example/v1")
    assert envs["ANKA_CHAT_MODEL"] == "my-org/custom-model"
    assert envs["OPENAI_API_KEY"] == "key-custom"
    assert chat.reasoning_effort == "medium"
    assert (chat.model_config.context_window, chat.model_config.output_limit) == (128000, 16000)

    # Effort on top of the selection: the row's effort is overridden, the rest stays.
    chat, _ = await create(llm_model_id=custom_mid, llm_effort="low")
    assert chat.model == "my-org/custom-model"
    assert chat.model_config.context_window == 128000
    assert chat.reasoning_effort == "low"

    # Effort only: the resolved default provider's model and limits stay.
    chat, _ = await create(llm_effort="max")
    assert chat.model == "global-model"
    assert chat.reasoning_effort == "max"
    assert chat.model_config is None  # the default row sets no limits

    # A model row deleted after selection: the thread falls back to the
    # resolved default (with a warning) instead of failing sandbox creation.
    store.update_provider("pv-custom", models=[{"model": "my-org/other-model", "is_default": True}])
    chat, _ = await create(llm_model_id=custom_mid)
    assert chat.model == "global-model"


# -- sandbox template / machine size (project overrides global) -------------


def _sandbox_step(store, thread_id="t-1234abcd") -> dict:
    events = [e for e in store.get_events(thread_id) if e["type"] == "sandbox.setup"]
    return next(e["payload"] for e in events if e["payload"]["step"] == "sandbox")


async def test_create_passes_the_project_template_and_no_size(config, store, caplog):
    """A project's template reaches provider.create; its vcpu/ram_mb do not.

    The fake provider has no ``sizing`` capability (E2B cannot size a sandbox
    per create — its size is fixed when the template is built), so the runner
    must not pass a size at all: a recorded number the sandbox never has reads
    as a setting that works. It must also say the project's size was ignored,
    in the log and in the setup step, instead of dropping it silently.
    """
    seed_project(store, template="proj-template", vcpu=4, ram_mb=8192)
    thread = make_thread(store)
    runner = make_runner(config, store, bus=EventBus(store))

    await runner._create(thread)

    p = runner.providers.provider
    assert (p.last_template, p.last_vcpu, p.last_ram_mb) == ("proj-template", None, None)
    payload = _sandbox_step(store)
    assert "template=proj-template" in payload["log_tail"]
    assert "size=(from the template's build)" in payload["log_tail"]
    assert "ignored vcpu=4 ram_mb=8192" in payload["log_tail"]
    assert "project ankacloud vcpu=4 ram_mb=8192 ignored" in caplog.text


async def test_create_says_nothing_about_a_size_nobody_asked_for(config, store, caplog):
    """A project without vcpu/ram_mb has nothing to ignore."""
    seed_project(store, template="proj-template")
    runner = make_runner(config, store, bus=EventBus(store))

    await runner._create(make_thread(store))

    assert "ignored" not in _sandbox_step(store)["log_tail"]
    assert "ignored" not in caplog.text


async def test_create_passes_the_size_to_a_provider_that_can_apply_it(config, store):
    """A provider with ``sizing`` gets the project's size, else the defaults."""
    seed_project(store, template="proj-template", vcpu=4, ram_mb=8192)
    provider = FakeProvider()
    provider.capabilities = provider.capabilities | {"sizing"}
    runner = AgentRunner(config, FakeProviderService(provider), store=store, events=EventBus(store))

    await runner._create(make_thread(store))

    assert (provider.last_template, provider.last_vcpu, provider.last_ram_mb) == (
        "proj-template", 4, 8192)
    assert "vcpu=4" in _sandbox_step(store)["log_tail"]


async def test_create_without_project_template_passes_none(config, store):
    """An unset project template falls back to the provider's default image."""
    seed_project(store)  # template/vcpu/ram_mb all NULL
    thread = make_thread(store)
    runner = make_runner(config, store, bus=EventBus(store))

    await runner._create(thread)

    p = runner.providers.provider
    assert (p.last_template, p.last_vcpu, p.last_ram_mb) == (None, None, None)
    assert "template=(provider default)" in _sandbox_step(store)["log_tail"]


async def test_create_names_the_provider_default_template_it_used(config, store):
    """A provider default template is the image the sandbox was built from.

    Reporting "(provider default)" for it hid which image a failing sandbox
    came from: the row looked like no template was involved at all, when the
    provider's own template was the one that had no `anka serve` in it.
    """
    seed_project(store)  # no project template
    runner = make_runner(config, store, bus=EventBus(store))
    runner.providers.provider.default_template = "ankacloud-v1"

    await runner._create(make_thread(store))

    payload = _sandbox_step(store)
    assert "template=ankacloud-v1" in payload["log_tail"]


async def test_create_project_template_overrides_thread_template(config, store):
    """The project's template wins over an ad-hoc thread template (home
    agent create_thread / POST /api/threads), and a project without its own
    template does not fall back to the thread's one."""
    seed_project(store, template="proj-template")
    thread = make_thread(store)
    store.update_thread(thread["id"], template="thread-template")
    runner = make_runner(config, store)

    await runner._create(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_template == "proj-template"

    store.update_project("p-1", template=None)
    await runner._create(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_template is None


async def test_create_repo_url_thread_ignores_project_settings(config, store):
    """A thread with only a repo_url has no project, so it keeps the global
    template even when some other project sets one."""
    seed_project(store, template="proj-template", vcpu=4, ram_mb=8192)
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], repo_url="https://github.com/o/other")
    runner = make_runner(config, store)

    await runner._create(store.get_thread(thread["id"]))

    p = runner.providers.provider
    assert (p.last_template, p.last_vcpu, p.last_ram_mb) == (None, None, None)


async def test_resume_does_not_touch_the_profile(config, store):
    """docs/SKILLS.md §5.5: a profile change only reaches sandboxes created after it.

    A resumed sandbox keeps the skills it was created with — no re-push, and
    nothing removed from it.
    """
    skill_dir = pathlib.Path(config.config_dir).expanduser() / "skills" / "x"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: x\ndescription: test skill\n---\n")
    runner = make_runner(config, store, bus=EventBus(store))
    sandbox = runner.providers.provider.sandbox
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], sandbox_id="sbx-1", sandbox_state="paused", sandbox_api_key="key")

    async def _noop(sandbox, thread, api_key, *, restore):
        pass

    runner._ensure_session = _noop
    await runner.ensure_ready(store.get_thread(thread["id"]))

    cmds = [c["cmd"] for c in sandbox.commands]
    assert not any("ankacloud-profile.tar.gz" in c for c in cmds)
    assert not any(c.startswith("rm -rf") or "rm -rf" in c for c in cmds)
    # the repo's own resume hook still runs
    assert any(".agents/resume" in c for c in cmds)
    # the resumed sandbox is recorded as running again (so the reconciler can
    # extend it during a long turn and pause it when the thread goes idle)
    assert store.get_thread(thread["id"])["sandbox_state"] == "running"
    steps = [e["payload"]["step"] for e in store.get_events(thread["id"])
             if e["type"] == "sandbox.setup"]
    assert "profile" not in steps


async def test_resume_restores_the_session_backup_before_the_session_is_recreated(config, store):
    """A recreated sandbox has no sessions/<id>.json. ensure_ready only
    restores a backup while it creates a session it cannot see yet, so a
    resumed sandbox whose session is gone must get the backup back before
    that, or the thread silently starts the conversation over."""
    from ankacloud.runner import SESSION_FILE

    runner = make_runner(config, store, bus=EventBus(store))
    sandbox = runner.providers.provider.sandbox
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], sandbox_id="sbx-1", sandbox_state="paused",
                        sandbox_api_key="key", session_backup='{"history": ["kept"]}')

    async def _noop(sandbox, thread, api_key, *, restore):
        pass

    runner._ensure_session = _noop
    await runner.ensure_ready(store.get_thread(thread["id"]))

    path = SESSION_FILE.format(session_id=thread["id"])
    assert sandbox.files[path] == '{"history": ["kept"]}'
    resume = [e for e in store.get_events(thread["id"]) if e["type"] == "sandbox.setup"
              and e["payload"]["step"] == "resume"]
    assert "restored" in resume[-1]["payload"]["log_tail"]


async def test_resume_says_so_when_neither_side_has_the_session(config, store):
    """A sandbox paused mid-turn comes back without sessions/<id>.json, and the
    backup only covers turns the control plane saw end. When neither has the
    conversation the next message starts a new one; the thread must say so
    instead of looking like a fresh conversation (observed live)."""
    from ankacloud.runner import SESSION_FILE

    runner = make_runner(config, store, bus=EventBus(store))
    sandbox = runner.providers.provider.sandbox
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], sandbox_id="sbx-1", sandbox_state="paused",
                        sandbox_api_key="key")

    async def _noop(sandbox, thread, api_key, *, restore):
        pass

    runner._ensure_session = _noop
    await runner.ensure_ready(store.get_thread(thread["id"]))

    assert SESSION_FILE.format(session_id=thread["id"]) not in sandbox.files
    resume = [e for e in store.get_events(thread["id"]) if e["type"] == "sandbox.setup"
              and e["payload"]["step"] == "resume"]
    assert "no backup; the conversation starts over" in resume[-1]["payload"]["log_tail"]


def _seed_skill(config, name="x"):
    d = pathlib.Path(config.config_dir).expanduser() / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test skill\n---\n")


def _tar_skills(runner) -> list[str]:
    """Skill directories in the tar the runner pushed into the sandbox."""
    import io
    import tarfile

    from ankacloud.memory.profile import TAR_PATH

    data = runner.providers.provider.sandbox.files[TAR_PATH]
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = tar.getnames()
    return sorted({n.split("/")[1] for n in names
                   if n.startswith("skills/") and n.count("/") == 1 and n != "skills/"})


class _PromptRecorder:
    """Capture what runner.prompt() sends, without a sandbox or a client."""

    def __init__(self, runner, monkeypatch):
        self.sent: list[str] = []
        sent = self.sent

        class FakeSession:
            async def prompt_stream(self, text):
                sent.append(text)
                return
                yield

        class FakeClient:
            def __init__(self, *a, **k): ...
            @classmethod
            def remote(cls, *a, **k): return cls()
            async def __aenter__(self): return self
            async def __aexit__(self, *e): return False
            async def get_session(self, session_id): return FakeSession()

        monkeypatch.setattr(runner_mod, "AnkaloopClient", FakeClient)
        sandbox = runner.providers.provider.sandbox

        async def _ready(thread):
            return sandbox, "key"

        runner.ensure_ready = _ready


async def test_unbound_thread_uses_every_skill_while_the_catalog_is_small(config, store, monkeypatch):
    """docs/SKILLS.md §5.7: at most ANKACLOUD_SKILLS_DEFAULT_BIND_MAX skills -> all of them."""
    _seed_skill(config, "b-skill")
    _seed_skill(config, "a-skill")
    runner = make_runner(config, store)
    rec = _PromptRecorder(runner, monkeypatch)
    thread = make_thread(store, project_id=None)

    [f async for f in runner.prompt(store.get_thread(thread["id"]), "do it")]

    # sorted, so the prompt prefix is stable between turns
    assert rec.sent == ["[skills: a-skill, b-skill]\ndo it"]


async def test_unbound_thread_carries_nothing_past_the_catalog_limit(config, store, monkeypatch):
    config.skills_default_bind_max = 2
    for name in ("a-skill", "b-skill", "c-skill"):
        _seed_skill(config, name)
    runner = make_runner(config, store)
    rec = _PromptRecorder(runner, monkeypatch)
    thread = make_thread(store, project_id=None)

    [f async for f in runner.prompt(store.get_thread(thread["id"]), "do it")]

    # Too many to fit the prefix: an honest empty list beats a truncated one.
    assert rec.sent == ["do it"]


async def test_unbound_thread_mounts_nothing_past_the_catalog_limit(config, store):
    """The sandbox has to agree with the prefix: no file, no discovery.

    A skill directory left in the sandbox is discoverable and auto-triggerable
    (ankaloop's ``SkillManager`` scans it, ``auto_trigger`` defaults to True),
    so an empty prefix alone would not keep a skill out of the agent's reach.
    """
    config.skills_default_bind_max = 2
    for name in ("a-skill", "b-skill", "c-skill"):
        _seed_skill(config, name)
    runner = make_runner(config, store)
    await runner._create(make_thread(store, project_id=None))

    assert _tar_skills(runner) == []


async def test_unbound_thread_mounts_every_skill_under_the_limit(config, store):
    _seed_skill(config, "b-skill")
    _seed_skill(config, "a-skill")
    runner = make_runner(config, store)
    await runner._create(make_thread(store, project_id=None))

    assert _tar_skills(runner) == ["a-skill", "b-skill"]


async def test_partial_binding_pushes_only_the_bound_skills(config, store):
    """Binding is exclusive: the unticked skills are not in the sandbox at all."""
    for name in ("a-skill", "b-skill", "c-skill"):
        _seed_skill(config, name)
    runner = make_runner(config, store)
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], skills_json='["b-skill"]')
    await runner._create(store.get_thread(thread["id"]))

    assert _tar_skills(runner) == ["b-skill"]


async def test_empty_binding_past_the_limit_mounts_no_skill(config, store):
    """Above the limit, "tick nothing" is a real answer — not the first N."""
    config.skills_default_bind_max = 1
    for name in ("a-skill", "b-skill"):
        _seed_skill(config, name)
    runner = make_runner(config, store)
    await runner._create(make_thread(store, project_id=None))

    assert _tar_skills(runner) == []


async def test_explicit_binding_wins_over_the_catalog_limit(config, store, monkeypatch):
    config.skills_default_bind_max = 1
    for name in ("a-skill", "b-skill"):
        _seed_skill(config, name)
    runner = make_runner(config, store)
    rec = _PromptRecorder(runner, monkeypatch)
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], skills_json='["b-skill"]')

    [f async for f in runner.prompt(store.get_thread(thread["id"]), "do it")]

    assert rec.sent == ["[skills: b-skill]\ndo it"]


async def test_prompt_skips_skills_that_no_longer_exist(config, store, monkeypatch):
    """docs/SKILLS.md §7: a deleted skill is not injected, and the skip is recorded."""
    _seed_skill(config, "live")
    _seed_skill(config, "gone")
    runner = make_runner(config, store, bus=EventBus(store))
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], skills_json='["live", "gone"]')
    (pathlib.Path(config.config_dir).expanduser() / "skills" / "gone").rename(
        pathlib.Path(config.config_dir).expanduser() / "elsewhere")

    rec = _PromptRecorder(runner, monkeypatch)

    frames = [f async for f in runner.prompt(store.get_thread(thread["id"]), "do it")]
    assert frames == []
    assert rec.sent == ["[skills: live]\ndo it"]
    notes = [e for e in store.get_events(thread["id"]) if e["type"] == "thread.skills"]
    assert len(notes) == 1 and "gone" in notes[0]["payload"]["log_tail"]
    assert "live" not in notes[0]["payload"]["log_tail"]


async def test_recreated_sandbox_replaces_the_profile(config, store):
    """A thread whose sandbox was lost gets the current skills, not the old ones."""
    _seed_skill(config)
    runner = make_runner(config, store)
    thread = make_thread(store, project_id=None)
    store.update_thread(thread["id"], sandbox_state="killed", sandbox_id=None)
    await runner._create(store.get_thread(thread["id"]))
    tar_cmds = [c["cmd"] for c in runner.providers.provider.sandbox.commands if "tar -xzf" in c["cmd"]]
    assert tar_cmds and tar_cmds[0].index("rm -rf") < tar_cmds[0].index("tar -xzf")
    assert "/home/user/.config/ankaloop/skills" in tar_cmds[0]


async def test_fresh_sandbox_extracts_without_wiping(config, store):
    _seed_skill(config)
    runner = make_runner(config, store)
    await runner._create(make_thread(store, project_id=None))
    tar_cmds = [c["cmd"] for c in runner.providers.provider.sandbox.commands if "tar -xzf" in c["cmd"]]
    assert tar_cmds and all("rm -rf" not in c for c in tar_cmds)


async def test_sandbox_row_carries_the_new_sandbox_id(config, store):
    """The Web status bar learns about a recreated sandbox from this row."""
    runner = make_runner(config, store, bus=EventBus(store))
    thread = make_thread(store, project_id=None)
    await runner._create(store.get_thread(thread["id"]))
    rows = [e["payload"] for e in store.get_events(thread["id"])
            if e["type"] == "sandbox.setup" and e["payload"]["step"] == "sandbox"]
    assert rows and f"sandbox_id={runner.providers.provider.sandbox.sandbox_id}" in rows[0]["log_tail"]


async def test_create_and_extend_use_the_stored_sandbox_timeout(config, store):
    """A timeout saved in the Web UI (SQLite) applies to create and extend."""
    store.set_setting("sandbox_timeout_seconds", "120")
    thread = make_thread(store, project_id=None)
    runner = make_runner(config, store)

    await runner._create(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_create_timeout == 120

    await runner.extend_timeout(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_set_timeout == 120


async def test_cleared_sandbox_timeout_falls_back_to_env(config, store, monkeypatch):
    monkeypatch.setenv("SANDBOX_TIMEOUT_SECONDS", "450")
    store.set_setting("sandbox_timeout_seconds", "120")
    thread = make_thread(store, project_id=None)
    runner = make_runner(config, store)

    await runner._create(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_create_timeout == 120

    store.delete_setting("sandbox_timeout_seconds")
    await runner.extend_timeout(store.get_thread(thread["id"]))
    assert runner.providers.provider.last_set_timeout == 450


async def test_runner_without_store_uses_the_config_timeout(config):
    config.sandbox_timeout_seconds = 321
    runner = AgentRunner(config, FakeProviderService())

    await runner.extend_timeout({"id": "t-1", "sandbox_id": "sbx-1"})

    assert runner.providers.provider.last_set_timeout == 321
