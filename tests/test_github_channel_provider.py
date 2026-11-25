"""GitHub secrets channel follows the thread's sandbox provider.

The channel writes E2B Secrets, so it must target the E2B backend the
thread's sandbox runs on (the provider row's api_key/domain, else the
E2B_API_KEY / E2B_DOMAIN environment), and a sandbox on another runtime
must not get E2B secrets written for it.
"""

import pytest
from conftest import FakeProviderService

import ankacloud.github.channel as channel_mod
from ankacloud.events import EventBus
from ankacloud.github.channel import e2b_opts, secrets_channel
from ankacloud.github.credentials import Token
from ankacloud.runner import AgentRunner
from ankacloud.sandbox.e2b import E2BSandboxProvider
from ankacloud.sandbox.providers import SandboxProviderService
from ankacloud.sandbox.tenki import TenkiSandboxProvider


class FakeCredentials:
    async def token_for(self, project):
        return Token(value="gh-tok", login="me")


class RecordingChannel:
    async def ensure(self, thread_id, token):
        return f"ankacloud-gh-{thread_id}"

    async def update(self, prefix, token):
        pass

    def rules(self, prefix):
        return {"rules": {"github.com": [{"transform": {"headers": {"Authorization": prefix}}}]}}

    async def destroy(self, prefix):
        pass


@pytest.fixture
def recorded(monkeypatch):
    """Capture the options every E2BSecretsChannel is built with."""
    made = []

    def factory(api_key, domain=None):
        made.append({"api_key": api_key, "domain": domain})
        return RecordingChannel()

    monkeypatch.setattr(channel_mod, "E2BSecretsChannel", factory)
    return made


def seed_project(store, **over):
    fields = dict(name="ankacloud", repo_url="https://github.com/o/r", project_id="p-1")
    fields.update(over)
    return store.create_project(**fields)


def seed_thread(store, project_id="p-1"):
    return store.create_thread(thread_id="t-1234abcd", title="Fix the Bug!", origin="web",
                               project_id=project_id)


class _KindOnly:
    """The provider row's kind and settings; create/connect go to a fake."""

    def __init__(self, live, fake):
        self.kind = live.kind
        self.settings = live.settings
        self._fake = fake

    def __getattr__(self, name):
        return getattr(self._fake, name)


class StoreBackedProviders(FakeProviderService):
    """FakeProviderService whose for_thread() reads the real provider rows.

    The runner resolves the thread's provider per call (the row's kind and
    settings); create/connect stay fake so no sandbox is ever created.
    """

    def __init__(self, store, config):
        super().__init__()
        self.service = SandboxProviderService(store, config, lambda k: None)

    def for_thread(self, thread, project=None):
        return _KindOnly(self.service.for_thread(thread, project), self.provider)

    def resolve(self, project=None):
        return self.service.resolve(project)


def make_runner(config, store, **kwargs):
    bus = EventBus(store)
    return AgentRunner(config, StoreBackedProviders(store, config), store=store,
                       events=bus, credentials=FakeCredentials(), **kwargs)


# -- channel construction --------------------------------------------------


def test_env_fallback_without_a_provider_row(config):
    opts = e2b_opts(E2BSandboxProvider({"api_key": "", "domain": ""}), config)
    assert opts == {"api_key": config.e2b_api_key, "domain": config.e2b_domain or None}


def test_provider_row_key_and_domain_win_over_env(config):
    provider = E2BSandboxProvider({"api_key": "e2b_row", "domain": "e2b.internal"})
    assert e2b_opts(provider, config) == {"api_key": "e2b_row", "domain": "e2b.internal"}


def test_empty_provider_fields_fall_back_to_env(config):
    config.e2b_domain = "env.internal"
    provider = E2BSandboxProvider({"api_key": "", "domain": ""})
    assert e2b_opts(provider, config) == {"api_key": config.e2b_api_key, "domain": "env.internal"}


def test_non_e2b_provider_has_no_channel(config):
    assert e2b_opts(TenkiSandboxProvider({"api_key": "tk"}), config) is None
    assert secrets_channel(TenkiSandboxProvider({"api_key": "tk"}), config) is None


# -- per-call resolution in the runner -------------------------------------


async def test_create_uses_the_thread_providers_e2b_key(config, store, recorded):
    """A stored E2B provider's key/domain reach the channel; env is fallback."""
    seed_project(store)
    store.create_sandbox_provider(
        name="self-hosted e2b", kind="custom:e2b", is_default=True, provider_id="sp-e2b",
        settings={"api_key": "e2b_row", "domain": "e2b.internal"})
    runner = make_runner(config, store)

    thread = seed_thread(store)
    await runner._create(thread)

    assert recorded == [{"api_key": "e2b_row", "domain": "e2b.internal"}]
    assert thread["github_secret"] == "ankacloud-gh-t-1234abcd"
    assert runner.providers.for_thread(thread).last_network is not None


async def test_create_falls_back_to_env_without_a_provider_row(config, store, recorded):
    seed_project(store)
    runner = make_runner(config, store)
    await runner._create(seed_thread(store))
    assert recorded == [{"api_key": config.e2b_api_key, "domain": config.e2b_domain or None}]


async def test_provider_edit_applies_to_the_next_sandbox(config, store, recorded):
    """Resolution is per call: saving a key in the Web UI needs no restart."""
    seed_project(store)
    row = store.create_sandbox_provider(name="e2b", kind="e2b", is_default=True,
                                        provider_id="sp-e2b", settings={"api_key": "first"})
    runner = make_runner(config, store)

    await runner._create(seed_thread(store))
    store.update_sandbox_provider(row["id"], settings={"api_key": "second"})
    await runner._create(store.get_thread("t-1234abcd"))

    assert [o["api_key"] for o in recorded] == ["first", "second"]


async def test_non_e2b_provider_skips_the_secret_injection(config, store, recorded):
    """A Tenki sandbox must not get E2B secrets, and says why."""
    seed_project(store)
    store.create_sandbox_provider(name="tenki", kind="tenki", is_default=True,
                                  provider_id="sp-tenki", settings={"api_key": "tk_x"})
    runner = make_runner(config, store)

    thread = seed_thread(store)
    await runner._create(thread)

    assert recorded == []
    assert thread["github_secret"] is None
    assert runner.providers.for_thread(thread).last_network is None
    assert "GH_TOKEN" not in runner.providers.for_thread(thread).last_envs
    events = [e for e in store.get_events("t-1234abcd") if e["type"] == "sandbox.setup"
              and e["payload"]["step"] == "github"]
    assert len(events) == 1
    assert events[0]["payload"]["ok"] is False
    assert "is not E2B" in events[0]["payload"]["log_tail"]


class RotatingCreds(FakeCredentials):
    def expires_soon(self):
        return True

    async def refresh(self):
        return Token(value="gh-tok-2")


async def test_rotation_targets_the_threads_e2b_provider(config, store, recorded):
    seed_project(store)
    store.create_sandbox_provider(name="e2b", kind="e2b", is_default=True,
                                  provider_id="sp-e2b", settings={"api_key": "e2b_row"})
    runner = make_runner(config, store)
    runner.credentials = RotatingCreds()

    await runner._rotate_if_needed({"id": "t-1234abcd", "github_secret": "pfx", "project_id": "p-1"})

    assert recorded == [{"api_key": "e2b_row", "domain": None}]


async def test_non_e2b_thread_does_not_rotate(config, store, recorded):
    seed_project(store)
    store.create_sandbox_provider(name="tenki", kind="tenki", is_default=True,
                                  provider_id="sp-tenki", settings={"api_key": "tk_x"})
    runner = make_runner(config, store)
    runner.credentials = RotatingCreds()

    await runner._rotate_if_needed({"id": "t-1234abcd", "github_secret": "pfx", "project_id": "p-1"})

    assert recorded == []


async def test_non_e2b_thread_destroys_only_the_record(config, store, recorded):
    seed_project(store)
    store.create_sandbox_provider(name="tenki", kind="tenki", is_default=True,
                                  provider_id="sp-tenki", settings={"api_key": "tk_x"})
    runner = make_runner(config, store)
    thread = seed_thread(store)
    store.update_thread(thread["id"], github_secret="ankacloud-gh-t-1234abcd")

    await runner._destroy_secrets(store.get_thread(thread["id"]))

    assert recorded == []
    assert store.get_thread(thread["id"])["github_secret"] is None


# -- the app no longer builds a startup channel ----------------------------


def test_main_does_not_build_a_startup_channel():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "ankacloud" / "main.py"
    assert "E2BSecretsChannel(" not in source.read_text()
