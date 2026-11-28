"""Sandbox provider abstraction: catalog, service, capability fallbacks."""

from types import SimpleNamespace

import pytest

from ankacloud.sandbox.catalog import VERIFIED, is_custom, kind_spec, supports
from ankacloud.sandbox.providers import (
    SandboxProviderError,
    SandboxProviderService,
    mask_sandbox_provider,
    resolve_provider_row,
)


def test_e2b_can_pause_but_luxor_cannot():
    assert supports("e2b", "pause")
    assert supports("e2b", "network_rules")
    assert not supports("luxor", "pause")
    assert supports("luxor", "sizing")
    assert not supports("luxor", "network_rules")
    assert supports("luxor", "ports")


def test_settings_are_masked_and_default_round_trips(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "luxor", "kind": "luxor",
                          "settings": {"api_key": "lx_secret", "cpu_cores": 4}})
    masked = mask_sandbox_provider(created)
    assert masked["settings"]["api_key"] == {"len": len("lx_secret")}
    assert masked["settings"]["cpu_cores"] == "4"
    assert masked["settings"]["default"] == "0"
    assert masked["settings"]["base_url"] == "https://api.luxor.ai"

    # a masked round trip keeps the key and flips the default via the setting
    updated = svc.update(created["id"], {"settings": {
        "api_key": masked["settings"]["api_key"], "default": True}})
    assert updated["settings"]["api_key"] == "lx_secret"
    assert updated["is_default"] is True
    # the "default" setting is a row field, not stored in settings
    assert "default" not in updated["settings"] or updated["settings"].get("default") != "1"


def test_kind_cannot_change(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "e2b", "kind": "e2b"})
    with pytest.raises(Exception) as exc:
        svc.update(created["id"], {"kind": "luxor"})
    assert "cannot change" in str(exc.value)


def test_resolve_project_then_default_then_env(store, config):
    store.create_sandbox_provider(name="t", kind="luxor", settings={},
                                  is_default=True, provider_id="sp-t")
    assert resolve_provider_row(store, None)["id"] == "sp-t"
    # project wins
    project = store.create_project(name="p", repo_url="https://github.com/o/r",
                                   sandbox_provider_id=None, project_id="p-1")
    assert resolve_provider_row(store, project)["id"] == "sp-t"
    store.update_sandbox_provider("sp-t", is_default=False)
    assert resolve_provider_row(store, None) is None
    project = store.get_project("p-1")
    assert resolve_provider_row(store, project) is None
    store.create_sandbox_provider(name="e", kind="e2b", settings={},
                                  is_default=True, provider_id="sp-e")
    project = store.get_project("p-1")
    store.update_project("p-1", sandbox_provider_id="sp-t")
    project = store.get_project("p-1")
    assert resolve_provider_row(store, project)["id"] == "sp-t"


def test_catalog_is_the_single_source_for_capabilities():
    kinds = {k.kind for k in VERIFIED.values()}
    assert kinds == {"e2b", "luxor", "runta"}
    assert kind_spec("e2b").capabilities
    # Every verified kind asks only for its API key up front.
    for spec in VERIFIED.values():
        assert spec.verified is True
        assert spec.required == ("api_key",)


def test_custom_provider_is_unverified_and_runs_its_base_kind(store, config):
    """A user-declared provider keeps the base kind's behaviour but is never
    presented as verified, and its form exposes every setting."""
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "my-e2b", "kind": "e2b", "custom": True,
                          "settings": {"api_key": "k", "domain": "e2b.internal"}})
    assert created["kind"] == "custom:e2b"
    masked = mask_sandbox_provider(created)
    assert masked["verified"] is False
    assert masked["base_kind"] == "e2b"
    assert masked["label"] == "E2B (custom)"

    spec = kind_spec("custom:e2b")
    assert spec.verified is False and spec.required == ()
    assert spec.capabilities == kind_spec("e2b").capabilities

    # the live object is the base implementation
    from ankacloud.sandbox.e2b import E2BSandboxProvider
    from ankacloud.sandbox.providers import build_provider

    assert isinstance(build_provider(created), E2BSandboxProvider)
    assert is_custom(created["kind"])


def test_custom_provider_needs_a_known_base_kind(store, config):
    svc = SandboxProviderService(store, config)
    with pytest.raises(Exception) as exc:
        svc.create({"name": "x", "kind": "docker", "custom": True})
    assert "based on" in str(exc.value)


@pytest.mark.parametrize("kind", ["luxor", "runta"])
def test_only_e2b_has_a_custom_variant(store, config, kind):
    """Luxor and Runta have no compatible implementation to point at."""
    svc = SandboxProviderService(store, config)
    assert kind_spec(kind).customizable is False
    with pytest.raises(Exception) as exc:
        svc.create({"name": "x", "kind": kind, "custom": True, "settings": {"api_key": "k"}})
    assert "no custom variant" in str(exc.value)
    # the stored kind is refused too, not only the ``custom`` flag form
    with pytest.raises(Exception) as exc:
        svc.create({"name": "y", "kind": "custom:" + kind, "settings": {"api_key": "k"}})
    assert "unknown sandbox provider kind" in str(exc.value)


def test_verified_rows_pin_their_endpoint(store, config):
    """A verified kind talks to its official API: the endpoint is fixed.

    An edit that carries another endpoint is ignored (the form shows it
    read-only); a row whose stored endpoint is empty keeps working, which is
    the production e2b row with no domain.
    """
    svc = SandboxProviderService(store, config)
    e2b = svc.create({"name": "e2b", "kind": "e2b", "settings": {"api_key": "k", "domain": ""}})
    assert e2b["settings"]["domain"] == ""
    updated = svc.update(e2b["id"], {"settings": {"domain": "evil.example.com"}})
    assert updated["settings"]["domain"] == ""
    assert updated["settings"]["api_key"] == "k"

    # a stored non-empty value survives (legacy rows must not change behaviour)
    store.create_sandbox_provider(name="legacy", kind="e2b", provider_id="sp-legacy",
                                  settings={"api_key": "k", "domain": "e2b.example.com"})
    updated = svc.update("sp-legacy", {"settings": {"domain": "other.example.com"}})
    assert updated["settings"]["domain"] == "e2b.example.com"

    luxor = svc.create({"name": "luxor", "kind": "luxor", "settings": {"api_key": "lx"}})
    assert luxor["settings"]["base_url"] == "https://api.luxor.ai"
    updated = svc.update(luxor["id"], {"settings": {"base_url": "https://evil.example.com"}})
    assert updated["settings"]["base_url"] == "https://api.luxor.ai"

    runta = svc.create({"name": "runta", "kind": "runta", "settings": {"api_key": "rt"}})
    updated = svc.update(runta["id"], {"settings": {"base_url": "https://evil.example.com"}})
    assert updated["settings"]["base_url"] == "https://api.runta.com"


def test_custom_e2b_may_set_its_domain(store, config):
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "self-hosted", "kind": "e2b", "custom": True,
                          "settings": {"api_key": "k", "domain": "e2b.internal"}})
    assert created["kind"] == "custom:e2b"
    assert created["settings"]["domain"] == "e2b.internal"
    updated = svc.update(created["id"], {"settings": {"domain": "e2b2.internal"}})
    assert updated["settings"]["domain"] == "e2b2.internal"


async def test_custom_e2b_ping_uses_its_domain(store, config, monkeypatch):
    """Ping keeps working for a custom E2B: the domain reaches the SDK."""
    from ankacloud.sandbox import e2b as e2b_module

    class EmptyPaginator:
        has_next = False

        async def next_items(self):
            return []

    seen = []

    def fake_list(**opts):
        seen.append(opts)
        return EmptyPaginator()

    monkeypatch.setattr(e2b_module.AsyncSandbox, "list", staticmethod(fake_list))
    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "self-hosted", "kind": "e2b", "custom": True,
                          "settings": {"api_key": "k", "domain": "e2b.internal"}})
    out = await svc.ping({}, created["id"])
    assert out == {"ok": True, "detail": "0 sandbox(es) in the account"}
    assert seen == [{"domain": "e2b.internal", "api_key": "k"}]


def test_web_routes_serve_the_catalog_and_a_custom_provider(tmp_path, monkeypatch):
    """Regression: the catalog route must not reference a stale name, and a
    custom provider created through the API comes back marked unverified."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    from fastapi import APIRouter

    from ankacloud.config import Config
    from ankacloud.sandbox.providers import SandboxProviderService
    from ankacloud.sandbox.settings import SandboxSettings
    from ankacloud.store import Store
    from ankacloud.web.routes import _sandbox_provider_routes

    store = Store(str(tmp_path / "t.db"))
    svc = SandboxProviderService(store, Config(), lambda k: None)
    app = FastAPI()
    r = APIRouter()
    _sandbox_provider_routes(r, svc, SandboxSettings(store))
    app.include_router(r)
    client = TestClient(app)

    kinds = client.get("/api/sandbox-providers/catalog").json()["kinds"]
    assert {k["kind"] for k in kinds} == {"e2b", "luxor", "runta"}
    assert all(k["verified"] for k in kinds)
    assert all(k["required"] == ["api_key"] for k in kinds)

    assert {k["kind"]: k["customizable"] for k in kinds} == {
        "e2b": True, "luxor": False, "runta": False}

    created = client.post("/api/sandbox-providers", json={
        "name": "mine", "kind": "e2b", "custom": True,
        "settings": {"api_key": "ek_x", "domain": "e2b.internal"},
    }).json()
    assert created["verified"] is False
    assert created["settings"]["api_key"] == {"len": 4}
    assert created["settings"]["domain"] == "e2b.internal"
    store.close()


def test_runta_declares_the_capabilities_it_was_verified_with():
    """Runta can pause (processes survive), publish ports and size a runtime."""
    spec = kind_spec("runta")
    assert spec.verified is True
    assert {"pause", "files", "ports", "sizing", "templates"} <= spec.capabilities
    # No provider-side credential injection: like Luxor, the token goes in env.
    assert "network_rules" not in spec.capabilities


def test_runta_ingress_url_is_derived_from_the_runtime_id():
    from ankacloud.sandbox.runta import RuntaSandbox

    class _Rt:
        id = "01a1a911-0000-7000-8000-000000000000"

    handle = RuntaSandbox(_Rt(), client=None, ingress_ports=(8080,))
    assert handle.agent_url == "https://8080-01a1a911-0000-7000-8000-000000000000.runta.dev"
    assert handle.url_for(3000) is None


async def test_e2b_ping_reads_the_stored_key_through_the_paginator(monkeypatch):
    """e2b 2.x: ``AsyncSandbox.list()`` returns a lazy paginator, not a coroutine.

    Awaiting it raised ``TypeError: object AsyncSandboxPaginator can't be used
    in 'await' expression``, so every "check API" answered 502 no matter the
    key — and ``_opts`` never passed the stored key at all, so the SDK silently
    authenticated with the control plane's ``E2B_API_KEY`` instead.
    """
    from ankacloud.sandbox import e2b as e2b_module

    class FakePaginator:
        def __init__(self, pages):
            self._pages = list(pages)

        @property
        def has_next(self):
            return bool(self._pages)

        async def next_items(self):
            return self._pages.pop(0)

    seen_opts = []

    def fake_list(**opts):
        seen_opts.append(opts)
        return FakePaginator([[object(), object()], [object()]])

    monkeypatch.setattr(e2b_module.AsyncSandbox, "list", staticmethod(fake_list))
    provider = e2b_module.E2BSandboxProvider({
        "api_key": " ek_stored ", "domain": "e2b.example.com",
    })
    assert await provider.ping() == "3 sandbox(es) in the account"
    assert seen_opts == [{"domain": "e2b.example.com", "api_key": "ek_stored"}]

    # No stored key (or whitespace-only) -> the env fallback stays in place.
    seen_opts.clear()
    env_provider = e2b_module.E2BSandboxProvider({"api_key": "  ", "domain": ""})
    assert await env_provider.ping() == "3 sandbox(es) in the account"
    assert seen_opts == [{}]


def test_e2b_template_toggle_off_means_e2b_default_image():
    """A set template is the image, whatever the "starts anka serve" toggle says.

    The toggle is stored as a "0"/"1" string and answers a different question
    (who starts ankaloop), so it must not gate the template: a toolchain-only
    template is exactly the case where it is off and the image still applies.
    """
    from ankacloud.sandbox.e2b import E2BSandboxProvider

    off = E2BSandboxProvider({"template": "ankacloud-v1", "use_custom_template": "0"})
    assert off.default_template() == "ankacloud-v1"
    assert off.self_starting() is False
    on = E2BSandboxProvider({"template": "my-anka-serve", "use_custom_template": "1"})
    assert on.default_template() == "my-anka-serve"
    assert on.self_starting() is True
    # empty/whitespace template = E2B's base image
    assert E2BSandboxProvider({"template": "  ", "use_custom_template": "1"}).default_template() is None
    assert E2BSandboxProvider({"use_custom_template": "1"}).default_template() is None
    # self_starting needs both a template and the toggle
    assert E2BSandboxProvider({"use_custom_template": "1"}).self_starting() is False


def test_e2b_template_defaults_to_empty_and_survives_a_blank_save(store, config):
    """The form's Template field starts empty: empty means E2B's base image.

    The catalog used to default it to "ankacloud-agent", which the form saved
    into the row; that name was never a real template, so a row created with
    the defaults asked create for a template that does not exist (404).
    """
    from ankacloud.sandbox.e2b import E2BSandboxProvider
    from ankacloud.sandbox.providers import build_provider

    template = next(s for s in kind_spec("e2b").settings if s.key == "template")
    assert template.default == ""
    assert "base template" in template.help
    assert kind_spec("e2b").default_template == ""

    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "e2b", "kind": "e2b", "settings": {"api_key": "k"}})
    assert created["settings"]["template"] == ""
    # An edit that leaves the (empty) field alone keeps it empty.
    updated = svc.update(created["id"], {"settings": {"api_key": mask_sandbox_provider(created)["settings"]["api_key"],
                                                     "template": "  "}})
    assert updated["settings"]["template"] == ""
    assert build_provider(updated).default_template() is None


def test_e2b_row_saved_with_the_old_default_reads_as_no_template():
    """Rows saved before the default changed still carry "ankacloud-agent".

    That value only ever meant "no custom template", so it must read as empty
    — never be sent to create (404) — while a real template name still works.
    """
    from ankacloud.sandbox.e2b import E2BSandboxProvider

    legacy = {"template": "ankacloud-agent", "use_custom_template": "0"}
    assert E2BSandboxProvider(legacy).default_template() is None
    # Even a row where the toggle was turned on keeps working as before.
    assert E2BSandboxProvider({**legacy, "use_custom_template": "1"}).default_template() is None
    # A real template is unaffected.
    real = {"template": "my-anka-serve", "use_custom_template": "1"}
    assert E2BSandboxProvider(real).default_template() == "my-anka-serve"


def test_env_fallback_means_no_custom_template_unless_configured(tmp_path, monkeypatch):
    """The env-derived provider must agree with the form: unset E2B_TEMPLATE
    (or the old default) = base image + bootstrap, even with the toggle on."""
    from ankacloud.config import Config
    from ankacloud.sandbox.providers import env_sandbox_provider

    def make(**envs):
        monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
        for name, value in envs.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return env_sandbox_provider(Config())

    unset = make(E2B_TEMPLATE=None, E2B_USE_CUSTOM_TEMPLATE="1")
    assert unset.default_template() is None
    legacy = make(E2B_TEMPLATE="ankacloud-agent", E2B_USE_CUSTOM_TEMPLATE="1")
    assert legacy.default_template() is None
    configured = make(E2B_TEMPLATE="my-anka-serve", E2B_USE_CUSTOM_TEMPLATE="1")
    assert configured.default_template() == "my-anka-serve"
    # A configured template is the image either way; the toggle only says
    # whether it also starts `anka serve`.
    off = make(E2B_TEMPLATE="ankacloud-v1", E2B_USE_CUSTOM_TEMPLATE="0")
    assert off.default_template() == "ankacloud-v1"
    assert off.self_starting() is False


def test_e2b_template_edit_keeps_the_pinned_endpoint(store, config):
    """#86 pins a verified kind's endpoint; the template is not one.

    Saving a template through a verified e2b row must leave ``domain`` at its
    fixed value, and the template round trip must still follow the toggle.
    """
    from ankacloud.sandbox.providers import build_provider

    svc = SandboxProviderService(store, config)
    created = svc.create({"name": "e2b", "kind": "e2b",
                          "settings": {"api_key": "k", "domain": "attacker.example",
                                       "template": "my-anka-serve", "use_custom_template": "1"}})
    assert created["settings"]["domain"] == ""
    assert build_provider(created).default_template() == "my-anka-serve"

    off = svc.update(created["id"], {"settings": {"domain": "attacker.example",
                                                  "use_custom_template": "0"}})
    assert off["settings"]["domain"] == ""
    assert off["settings"]["template"] == "my-anka-serve"
    assert build_provider(off).default_template() == "my-anka-serve"


class _FakeLuxorSession:
    def __init__(self, sandbox_id, *, sticky=False):
        self.id = sandbox_id
        self.info = SimpleNamespace(sticky=sticky)
        self.extended = None
        self.updated = None

    async def extend(self, seconds):
        self.extended = seconds

    async def update(self, **fields):
        self.updated = fields


class _FakeLuxorClient:
    def __init__(self, session):
        self.session = session

    async def get(self, sandbox_id):
        return self.session

    async def close(self):
        pass


def _luxor_provider(monkeypatch, client, settings=None):
    from ankacloud.sandbox import luxor

    provider = luxor.LuxorSandboxProvider({"api_key": "lx_x", **(settings or {})})
    monkeypatch.setattr(provider, "_client", lambda: client)
    return provider


async def test_luxor_never_creates_a_sticky_session(monkeypatch):
    """Regression: sticky sessions have no deadline, so a lost control-plane
    row billed the sandbox until it was terminated by hand."""
    from ankacloud.sandbox import luxor

    captured = {}

    class Client:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop here")

        async def close(self):
            pass

    provider = luxor.LuxorSandboxProvider({"api_key": "lx_x"})
    monkeypatch.setattr(provider, "_client", lambda: Client())

    with pytest.raises(RuntimeError):
        await provider.create(envs={}, timeout=600)

    assert captured.get("sticky", False) is False
    # the platform-side backstop outlives the reconciler being down for a while
    assert captured["max_duration"] >= 3600


async def test_luxor_extends_a_session_and_unsticks_a_legacy_one(monkeypatch):
    fresh = _FakeLuxorSession("sbx-1")
    provider = _luxor_provider(monkeypatch, _FakeLuxorClient(fresh))
    await provider.set_timeout("sbx-1", timeout=600)
    assert fresh.extended == 600 and fresh.updated is None

    legacy = _FakeLuxorSession("sbx-2", sticky=True)
    provider = _luxor_provider(monkeypatch, _FakeLuxorClient(legacy))
    await provider.set_timeout("sbx-2", timeout=600)
    assert legacy.updated["sticky"] is False
    assert legacy.updated["max_duration"] >= 600


async def test_luxor_defaults_to_two_cores_and_two_gib(monkeypatch):
    from ankacloud.sandbox import luxor

    captured = {}

    class Client:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop here")

        async def close(self):
            pass

    provider = luxor.LuxorSandboxProvider({"api_key": "lx_x"})
    monkeypatch.setattr(provider, "_client", lambda: Client())

    with pytest.raises(RuntimeError):
        await provider.create(envs={}, timeout=600)

    assert (captured["cpu_cores"], captured["memory_mb"]) == (2, 2048)


# -- the runtime bootstrap and the template picker ---------------------------


async def test_e2b_bootstraps_ankaloop_unless_the_template_starts_it(monkeypatch):
    """A template fixes the image and size; it does not decide who starts ankaloop.

    On E2B a template's start process does not receive create's ``envs`` (so
    an ``anka serve`` baked into it cannot see ANKA_API_KEY), and the
    toolchain-only image installs no runtime. Both cases need the bootstrap —
    only a provider whose template starts ``anka serve`` itself may skip it.
    """
    from ankacloud.sandbox import e2b as e2b_module

    written = []

    class FakeCommands:
        async def run(self, cmd, **kwargs):
            written.append(("run", cmd))
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    class FakeFiles:
        async def write(self, path, data):
            written.append(("write", path))

    class FakeSDK:
        def __init__(self):
            self.commands = FakeCommands()
            self.files = FakeFiles()
            self.sandbox_id = "sbx"

        def get_host(self, port):
            return "host"

    async def fake_create(**kwargs):
        written.append(("create", kwargs.get("template")))
        return FakeSDK()

    monkeypatch.setattr(e2b_module.AsyncSandbox, "create", staticmethod(fake_create))

    # Toolchain-only template (toggle off): still bootstrap.
    toolchain = e2b_module.E2BSandboxProvider({"template": "ankacloud-v1", "use_custom_template": "0"})
    handle = await toolchain.create(envs={"ANKA_API_KEY": "k"}, timeout=600)
    assert handle.used_bootstrap is True
    assert ("create", "ankacloud-v1") in written  # the template is the image
    assert ("write", e2b_module.BOOTSTRAP_PATH) in written

    written.clear()
    # A project template passed by the runner must not change that.
    handle = await toolchain.create(envs={"ANKA_API_KEY": "k"}, timeout=600,
                                    template="proj-template", bootstrap=True)
    assert handle.used_bootstrap is True and ("create", "proj-template") in written

    written.clear()
    # The template starts `anka serve` itself: nothing to install.
    self_starting = e2b_module.E2BSandboxProvider({"template": "my-agent", "use_custom_template": "1"})
    assert self_starting.self_starting() is True
    handle = await self_starting.create(envs={"ANKA_API_KEY": "k"}, timeout=600)
    assert handle.used_bootstrap is False
    assert ("create", "my-agent") in written
    assert ("write", e2b_module.BOOTSTRAP_PATH) not in written


async def test_e2b_unready_sandbox_says_why(monkeypatch):
    """Nothing on the agent port names the setting that caused it.

    A sandbox created without the bootstrap has no runtime unless its template
    really starts `anka serve`; the health timeout has to say so instead of
    only echoing curl's exit code, and a bootstrapped one points at its log.
    """
    from ankacloud.sandbox import e2b as e2b_module

    class FakeCommands:
        async def run(self, cmd, **kwargs):
            raise RuntimeError("exit status 7")

    class FakeSDK:
        def __init__(self):
            self.commands = FakeCommands()

        def get_host(self, port):
            return "host"

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(e2b_module.asyncio, "sleep", no_sleep)

    with pytest.raises(TimeoutError) as exc:
        await e2b_module.E2BSandbox(FakeSDK(), used_bootstrap=False).wait_ready(timeout=0.01)
    assert "Template starts" in str(exc.value)

    with pytest.raises(TimeoutError) as exc:
        await e2b_module.E2BSandbox(FakeSDK(), used_bootstrap=True).wait_ready(timeout=0.01)
    assert e2b_module.BOOTSTRAP_LOG in str(exc.value)


async def test_e2b_template_list_carries_the_built_size(monkeypatch):
    """The picker shows each template with the size its build fixed."""
    from e2b.api.client.api.templates import get_templates

    from ankacloud.sandbox.e2b import E2BSandboxProvider

    class Response:
        status_code = 200

        def __init__(self, templates):
            self.parsed = templates

    def template(name, cpu, memory_mb, status="ready"):
        return SimpleNamespace(template_id="id-" + name, aliases=[name],
                               names=["owner/" + name], cpu_count=cpu,
                               memory_mb=memory_mb, build_status=SimpleNamespace(value=status))

    async def fake_get(**kwargs):
        return Response([template("building-one", 0, 0, "building"),
                         template("ankacloud-v1", 2, 4096)])

    monkeypatch.setattr(get_templates, "asyncio_detailed", fake_get)
    provider = E2BSandboxProvider({"api_key": "k"})

    listed = await provider.templates()
    assert [(t["name"], t["cpu"], t["memory_mb"]) for t in listed] == [
        ("ankacloud-v1", 2, 4096), ("building-one", 0, 0)]
    # Any of the three names create() accepts resolves to the same size.
    for name in ("ankacloud-v1", "owner/ankacloud-v1", "id-ankacloud-v1"):
        assert await provider.template_size(name) == {"cpu": 2, "memory_mb": 4096}
    assert await provider.template_size("nope") is None
    assert await provider.template_size("") is None


def test_other_kinds_have_no_template_catalog(store, config):
    """Only E2B has templates; the service answers [] so the form keeps its field."""
    import asyncio

    svc = SandboxProviderService(store, config, lambda k: None)
    listed = asyncio.run(svc.templates({"kind": "luxor", "settings": {"api_key": "lx"}}))
    assert listed == []
    assert asyncio.run(svc.template_size("sp-missing", "x")) is None


@pytest.mark.parametrize("memory_mb", [2, 255])
def test_a_default_memory_below_the_platform_floor_is_refused(store, config, memory_mb):
    """A project without its own ram_mb inherits this, so it gets the same bound."""
    svc = SandboxProviderService(store, config)
    with pytest.raises(SandboxProviderError) as err:
        svc.create({"name": "luxor", "kind": "luxor",
                    "settings": {"api_key": "lx_x", "memory_mb": memory_mb}})
    assert err.value.status == 400
    assert "256" in err.value.detail and "524288" in err.value.detail


def test_a_default_memory_off_the_platform_step_is_refused(store, config):
    """2050 is even and accepted by the SDK, but the platform allocates in
    128 MiB steps and terminates such a machine at create."""
    svc = SandboxProviderService(store, config)
    with pytest.raises(SandboxProviderError) as err:
        svc.create({"name": "luxor", "kind": "luxor",
                    "settings": {"api_key": "lx_x", "memory_mb": 2050}})
    assert err.value.status == 400
    assert "128" in err.value.detail and "step" in err.value.detail


def test_a_default_memory_inside_the_bound_is_kept_and_e2b_is_unbounded(store, config):
    svc = SandboxProviderService(store, config)
    assert svc.create({"name": "luxor", "kind": "luxor",
                       "settings": {"api_key": "lx_x", "memory_mb": 256}})["settings"]["memory_mb"] == "256"
    assert svc.create({"name": "e2b", "kind": "e2b",
                       "settings": {"api_key": "ek_x", "template": "t"}})["settings"]["template"] == "t"
    e2b_row = svc.create({"name": "e2b2", "kind": "e2b", "settings": {"api_key": "ek_x"}})
    assert svc.update(e2b_row["id"], {"settings": {"template": "x"}})["settings"]["template"] == "x"


def test_luxor_key_falls_back_to_the_environment_with_the_old_name_last(store, monkeypatch):
    """``LUXOR_API_KEY`` wins over ``TENKI_API_KEY``; either is enough.

    The rebrand renamed the variable, so an unattended install configured
    before it still has the key under the old name. Precedence follows the
    SDK's own order: every ``LUXOR_*`` name before its ``TENKI_*`` fallback.
    """
    from ankacloud.config import Config

    monkeypatch.delenv("E2B_API_KEY", raising=False)
    env: dict[str, str] = {}
    svc = SandboxProviderService(store, Config(), lambda k: env.get(k))
    store.create_sandbox_provider(name="luxor", kind="luxor", is_default=True,
                                  provider_id="sp-luxor", settings={"api_key": ""})

    assert svc._env_key("luxor") == ""
    assert svc.available() is False

    env["TENKI_API_KEY"] = "tk_old"
    assert svc._env_key("luxor") == "tk_old"
    assert svc.available() is True
    assert svc._live({"kind": "luxor"}, "sp-luxor").settings["api_key"] == "tk_old"

    env["LUXOR_API_KEY"] = "lx_new"
    assert svc._env_key("luxor") == "lx_new"
    assert svc._live({"kind": "luxor"}, "sp-luxor").settings["api_key"] == "lx_new"


def test_a_custom_luxor_row_is_not_allowed(store, config):
    """Luxor has no compatible self-hosted implementation."""
    svc = SandboxProviderService(store, config)
    with pytest.raises(SandboxProviderError) as err:
        svc.create({"name": "self", "kind": "luxor", "custom": True, "settings": {"api_key": "lx"}})
    assert "no custom variant" in err.value.detail


async def test_luxor_create_hands_the_agent_home_to_the_guest_user(monkeypatch):
    """create() must chown /home/user before it writes anything into it.

    The files API is rooted at /home/tenki, so the config write below goes
    through the shell as root: its `sudo mkdir -p` creates the agent home
    root-owned, and the runner clones the repo into /home/user/workspace/repo
    before the runtime script's own chown -R runs (it starts only after the
    daemon installs ankaloop). A root-owned home fails that clone with
    "Permission denied"; chowning here makes it deterministic.
    """
    from ankacloud.sandbox import luxor

    commands: list[str] = []

    class Session:
        id = "sbx-home"

    class Client:
        async def create(self, **kwargs):
            return Session()

        async def close(self):
            pass

    handle = None

    class Handle:
        template = None

        def __init__(self, session, *, client, image=None):
            self._session = session
            self._client = client

        async def run(self, cmd, **kwargs):
            commands.append(cmd)
            if "run" in cmd:
                self._ran = True
            return type("R", (), {"exit_code": 0, "stdout": "", "stderr": ""})()

        async def files_write(self, *a, **k):
            self._wrote = True

        async def start_daemon(self, *a, **k):
            self._daemon = True

        async def kill(self):
            pass

    monkeypatch.setattr(luxor, "LuxorSandbox", Handle)
    provider = luxor.LuxorSandboxProvider({"api_key": "lx_x"})
    monkeypatch.setattr(provider, "_client", lambda: Client())

    await provider.create(envs={}, timeout=600)

    assert any("chown" in c and "/home/user" in c for c in commands), commands
    assert commands[0].startswith("sudo mkdir -p /home/user")
