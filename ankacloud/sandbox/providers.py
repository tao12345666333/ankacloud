"""SandboxProviderService: which sandbox runtime a thread's sandbox runs on.

A thread's sandbox is created by its project's sandbox provider, else the
global default provider, else the environment-derived E2B settings (so an
existing deployment keeps working without touching the Web UI). The provider
row carries the kind (``catalog.CATALOG``), the settings its form shows, and
the API key — stored plaintext in SQLite like an LLM provider's key and always
returned masked.

``build`` turns a row into a live provider object; the runner calls it on
every create, so editing a provider in the Web UI takes effect for the next
sandbox without a restart. The env fallback is built once and cached, because
``E2BSandboxProvider`` holds no per-call state.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from ..config import Config
from ..instance import resolve_instance_id
from ..store import (
    DuplicateSandboxProviderName,
    SandboxProviderInUse,
    Store,
)
from .base import SandboxProvider
from .catalog import (
    CUSTOM_PREFIX,
    SizeBound,
    UnknownKind,
    base_kind,
    can_customize,
    catalog,
    is_custom,
    kind_spec,
)
from .daytona import DaytonaSandboxProvider
from .docker import DockerSandboxProvider
from .e2b import E2BSandboxProvider
from .gmi import GmiSandboxProvider
from .instabox import InstaboxSandboxProvider
from .kookabox import KookaboxSandboxProvider
from .runta import RuntaSandboxProvider
from .sandcovery import SandcoverySandboxProvider
from .settings import SandboxSettings
from .tensorlake import TensorlakeSandboxProvider
from .luxor import LuxorSandboxProvider

logger = logging.getLogger(__name__)

#: The environment variable each kind's key falls back to.
_ENV_KEYS = {"e2b": "E2B_API_KEY", "luxor": "LUXOR_API_KEY", "runta": "RUNTA_API_KEY",
             "gmi": "GMI_SANDBOX_API_KEY", "instabox": "INSTABOX_API_KEY",
             "tensorlake": "TENSORLAKE_API_KEY", "daytona": "DAYTONA_API_KEY",
             "sandcovery": "SANDCOVERY_API_KEY", "kookabox": "KOOKABOX_API_KEY"}

#: Names an older control plane read for the same key. Still honoured, after
#: the current one, so an unattended install that was configured before the
#: rebrand keeps working.
_LEGACY_ENV_KEYS = {"luxor": "TENKI_API_KEY"}

# Implementation per verified kind. A custom kind (``custom:<kind>``) runs
# its base kind's implementation; the catalog only changes how it is presented.
_KIND_CLASSES = {
    "e2b": E2BSandboxProvider,
    "docker": DockerSandboxProvider,
    "luxor": LuxorSandboxProvider,
    "runta": RuntaSandboxProvider,
    "gmi": GmiSandboxProvider,
    "instabox": InstaboxSandboxProvider,
    "tensorlake": TensorlakeSandboxProvider,
    "daytona": DaytonaSandboxProvider,
    "sandcovery": SandcoverySandboxProvider,
    "kookabox": KookaboxSandboxProvider,
}


class SandboxProviderError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def mask_settings(spec_kind: str, settings: dict) -> dict:
    """Replace every secret setting's value by its length."""
    out = dict(settings)
    for setting in kind_spec(spec_kind).settings:
        if setting.secret:
            out[setting.key] = {"len": len(settings.get(setting.key) or "")}
    return out


def mask_sandbox_provider(provider: dict) -> dict:
    out = dict(provider)
    spec = kind_spec(provider["kind"])
    out["settings"] = mask_settings(provider["kind"], provider.get("settings") or {})
    out["verified"] = spec.verified
    out["base_kind"] = base_kind(provider["kind"])
    out["label"] = spec.label
    for setting in spec.settings:
        if setting.row_field:
            # The form shows the row field as a setting; keep them in sync.
            out["settings"][setting.key] = "1" if provider.get(setting.row_field) else "0"
    return out


def _memory_bound(spec_kind: str) -> SizeBound | None:
    """The RAM bound a kind declares, for its own default-memory setting.

    ``size_default`` falls back to this setting when a project sets no
    ``ram_mb``, so it is the same number the provider validates at create time.
    """
    try:
        spec = kind_spec(spec_kind)
    except UnknownKind:
        return None
    return next((b for b in spec.size_bounds if b.field == "ram_mb"), None)


def _clean_settings(spec_kind: str, body: dict, stored: dict | None = None) -> dict:
    """Validate form values against the kind's settings.

    A secret setting accepts a string (set it), ``{"len": n}`` (keep the stored
    one — that is what the masked GET returns) or null (clear it). A setting
    with a ``row_field`` (the default flag) is not stored in ``settings``.

    An ``endpoint`` setting is pinned on a verified kind: its implementation
    is the official one, so the value is always the kind's fixed default (or
    what a legacy row already stores — such a row must keep working). Only a
    custom kind takes the user's value.
    """
    stored = stored or {}
    clean: dict = {}
    pinned = not is_custom(spec_kind)
    for setting in kind_spec(spec_kind).settings:
        if setting.row_field:
            continue
        if pinned and setting.endpoint:
            clean[setting.key] = stored.get(setting.key) or setting.default
            continue
        if setting.key not in body:
            clean[setting.key] = stored.get(setting.key) or setting.default
            continue
        value = body[setting.key]
        if setting.secret:
            if isinstance(value, dict):
                clean[setting.key] = stored.get(setting.key) or ""
            elif value is None:
                clean[setting.key] = ""
            else:
                clean[setting.key] = str(value).strip()
            continue
        if setting.kind == "bool":
            clean[setting.key] = "1" if value in (True, "1", "true", "on") else "0"
            continue
        if setting.kind == "int":
            if value in (None, ""):
                clean[setting.key] = setting.default
                continue
            try:
                n = int(value)
            except (TypeError, ValueError):
                raise SandboxProviderError(400, f"{setting.label} must be a number") from None
            if n <= 0:
                raise SandboxProviderError(400, f"{setting.label} must be positive")
            bound = _memory_bound(spec_kind) if setting.key == "memory_mb" else None
            if bound is not None:
                # The provider would reject this as the sandbox's size, and a
                # project that leaves ram_mb empty inherits it.
                if n < bound.minimum:
                    raise SandboxProviderError(
                        400,
                        f"{setting.label} is {n}, but this provider accepts "
                        f"{bound.minimum}–{bound.maximum}; a project without its own "
                        "RAM would fail at sandbox creation. That looks like gigabytes "
                        "in a megabytes field: 2 GB is 2048.",
                    )
                if n > bound.maximum:
                    raise SandboxProviderError(
                        400,
                        f"{setting.label} is {n}, but this provider accepts "
                        f"{bound.minimum}–{bound.maximum}.",
                    )
                if n % bound.step:
                    raise SandboxProviderError(
                        400,
                        f"{setting.label} is {n}, but this provider allocates memory "
                        f"in {bound.step} MiB steps; use a multiple of {bound.step} "
                        f"(the next valid value is {(n // bound.step + 1) * bound.step}).",
                    )
            clean[setting.key] = str(n)
            continue
        clean[setting.key] = str(value or "").strip() or setting.default
    return clean


def _has_default(spec_kind: str, body: dict) -> bool:
    return "is_default" in body or any(
        s.key in (body.get("settings") or {}) for s in kind_spec(spec_kind).settings if s.row_field
    )


def _is_default(spec_kind: str, body: dict, settings: dict) -> bool:
    """``is_default`` from the row field or the form's mirrored setting."""
    for setting in kind_spec(spec_kind).settings:
        if setting.row_field and setting.key in settings:
            return settings[setting.key] in (True, "1", "true", "on")
    return bool(body.get("is_default"))


def _kind_from_body(body: dict) -> str:
    """The stored kind a create request asks for.

    ``{"kind": "e2b"}`` is a verified provider; ``{"custom": true,
    "kind": "e2b"}`` is a user-declared variant of E2B, stored as
    ``custom:e2b`` so it is never presented (or defaulted) as verified. Only
    a kind with a ``customizable`` catalog entry has a custom variant.
    """
    raw = (body.get("kind") or "").strip()
    if body.get("custom"):
        if is_custom(raw):
            raw = base_kind(raw)
        if raw not in _KIND_CLASSES:
            raise SandboxProviderError(400, f"a custom provider must be based on one of "
                                            f"{', '.join(sorted(_KIND_CLASSES))}")
        if not can_customize(raw):
            raise SandboxProviderError(400, f"{raw} has no custom variant; only "
                                            f"{', '.join(k for k in _KIND_CLASSES if can_customize(k))} "
                                            f"can be self-hosted")
        return CUSTOM_PREFIX + raw
    try:
        kind_spec(raw)
    except UnknownKind as exc:
        raise SandboxProviderError(400, str(exc)) from None
    return raw


def env_sandbox_provider(config: Config, *, instance_id: str = "") -> SandboxProvider:
    """The environment-derived E2B provider (E2B_API_KEY etc.)."""
    return E2BSandboxProvider({
        "api_key": config.e2b_api_key,
        "domain": config.e2b_domain or "",
        "template": config.e2b_template,
        "use_custom_template": "1" if config.e2b_use_custom_template else "0",
    }, instance_id=instance_id)


def build_provider(row: dict, *, instance_id: str = "") -> SandboxProvider:
    """A live provider object for a stored row (raises UnknownKind)."""
    cls = _KIND_CLASSES.get(base_kind(row["kind"]))
    if cls is None:
        raise UnknownKind(f"unknown sandbox provider kind {row['kind']!r}")
    return cls(row.get("settings") or {}, instance_id=instance_id)


def resolve_provider_row(store: Store, project: dict | None) -> dict | None:
    """The provider row for a sandbox: project → global default → None (env)."""
    if project and project.get("sandbox_provider_id"):
        row = store.get_sandbox_provider(project["sandbox_provider_id"])
        if row is not None:
            return row
    return store.get_default_sandbox_provider()


class SandboxProviderService:
    def __init__(self, store: Store, config: Config,
                 env: Callable[[str], str | None] | None = None) -> None:
        self.store = store
        self.config = config
        self._env = env
        self._env_provider: SandboxProvider | None = None
        self._resolved_instance_id: str | None = None
        # Machine-size fallback (sandbox/settings.py: Web UI, then env).
        self.settings = SandboxSettings(store, env)

    @property
    def instance_id(self) -> str:
        """This control plane's stable instance id (generated once in SQLite)."""
        if self._resolved_instance_id is None:
            override = ""
            if self._env is not None:
                override = (self._env("ANKACLOUD_INSTANCE_ID") or "").strip()
            if not override:
                override = (getattr(self.config, "instance_id", "") or "").strip()
            self._resolved_instance_id = resolve_instance_id(self.store, override)
        return self._resolved_instance_id

    # -- rows ---------------------------------------------------------------

    def create(self, body: dict) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise SandboxProviderError(400, "name is required")
        kind = _kind_from_body(body)
        settings = body.get("settings") or {}
        try:
            return self.store.create_sandbox_provider(
                name=name,
                kind=kind,
                settings=_clean_settings(kind, settings),
                is_default=_is_default(kind, body, settings),
                provider_id="sp-" + uuid.uuid4().hex[:12],
            )
        except DuplicateSandboxProviderName:
            raise SandboxProviderError(409, f"sandbox provider name {name!r} already exists") from None

    def get(self, provider_id: str) -> dict:
        row = self.store.get_sandbox_provider(provider_id)
        if row is None:
            raise SandboxProviderError(404, "sandbox provider not found")
        return row

    def list(self) -> list[dict]:
        return self.store.list_sandbox_providers()

    def update(self, provider_id: str, body: dict) -> dict:
        row = self.get(provider_id)
        kind = row["kind"]
        fields: dict = {}
        if "name" in body:
            name = (body.get("name") or "").strip()
            if not name:
                raise SandboxProviderError(400, "name is required")
            fields["name"] = name
        if "kind" in body and (body.get("kind") or "").strip() != kind:
            # Settings mean different things per kind; switching kinds would
            # silently reinterpret them (a Luxor image as an E2B template).
            raise SandboxProviderError(400, "a sandbox provider's kind cannot change; create a new one")
        if "settings" in body:
            fields["settings"] = _clean_settings(kind, body.get("settings") or {}, row.get("settings"))
        if _has_default(kind, body):
            fields["is_default"] = _is_default(kind, body, body.get("settings") or {})
        try:
            return self.store.update_sandbox_provider(provider_id, **fields)
        except DuplicateSandboxProviderName:
            raise SandboxProviderError(409, f"sandbox provider name {fields.get('name')!r} already exists") from None

    def delete(self, provider_id: str) -> None:
        self.get(provider_id)
        try:
            self.store.delete_sandbox_provider(provider_id)
        except SandboxProviderInUse as exc:
            raise SandboxProviderError(409, str(exc)) from None

    async def ping(self, body: dict, provider_id: str | None = None) -> dict:
        """Create nothing: ask the provider's API whether the key works."""
        provider = self._live(body, provider_id)
        try:
            detail = await provider.ping()
        except Exception as exc:
            raise SandboxProviderError(502, f"{provider.kind}: {type(exc).__name__}: {exc}") from None
        return {"ok": True, "detail": detail}

    def _env_key(self, kind: str) -> str:
        """The key a kind falls back to from the environment, if it has one.

        The current name wins; a deployment configured before the Luxor
        rebrand still answers through ``TENKI_API_KEY``.
        """
        if self._env is None:
            return ""
        base = base_kind(kind)
        names = [n for n in (_ENV_KEYS.get(base), _LEGACY_ENV_KEYS.get(base)) if n]
        for name in names:
            value = self._env(name)
            if value:
                return value
        return ""

    # -- live providers -------------------------------------------------------

    def resolve(self, project: dict | None) -> dict:
        """The provider row a sandbox for ``project`` runs on, or an env marker.

        Returns ``{"id": ..., "name": ..., "kind": ...}`` for a stored provider
        and ``{"id": None, "name": "environment", "kind": "e2b"}`` for the env
        fallback — the thread records the id, so a later edit to the provider
        does not change where its running sandbox lives.
        """
        row = resolve_provider_row(self.store, project)
        if row is None:
            return {"id": None, "name": "environment (E2B_API_KEY)", "kind": "e2b"}
        return {"id": row["id"], "name": row["name"], "kind": row["kind"]}

    def for_thread(self, thread: dict, project: dict | None = None) -> SandboxProvider:
        """The provider a thread's sandbox was created by.

        A thread records the provider it used; if that row is gone (deleted
        while the sandbox lived) the project/global default takes over, and
        without one the environment does.
        """
        provider_id = thread.get("sandbox_provider_id")
        if provider_id:
            row = self.store.get_sandbox_provider(provider_id)
            if row is not None:
                return build_provider(row, instance_id=self.instance_id)
            logger.warning("sandbox provider %s of thread %s is gone; using the default",
                           provider_id, thread.get("id"))
        row = resolve_provider_row(self.store, project)
        if row is not None:
            return build_provider(row, instance_id=self.instance_id)
        return self.env_provider()

    async def templates(self, body: dict, provider_id: str | None = None) -> list[dict]:
        """The templates a provider's account can start a sandbox from.

        Only E2B has a template catalog; another kind answers an empty list so
        the form keeps its free-text field.
        """
        provider = self._live(body, provider_id)
        list_templates = getattr(provider, "templates", None)
        if list_templates is None:
            return []
        try:
            return await list_templates()
        except Exception as exc:
            raise SandboxProviderError(502, f"{provider.kind}: {type(exc).__name__}: {exc}") from None

    async def template_size(self, provider_id: str, name: str) -> dict | None:
        """A template's built-in size, or None when it cannot be resolved.

        Best effort on purpose: it only fills a read-only hint in the form, so
        an unreachable API or an unknown name must not fail the request.
        """
        try:
            provider = self._live({"settings": {"template": name}}, provider_id)
            size_of = getattr(provider, "template_size", None)
            return None if size_of is None else await size_of(name)
        except Exception:
            return None

    def _live(self, body: dict, provider_id: str | None) -> SandboxProvider:
        """A live provider from an unsaved form (``body``) or a stored row."""
        row = self.get(provider_id) if provider_id else None
        kind = (body.get("kind") or (row or {}).get("kind") or "").strip()
        try:
            kind_spec(kind)
        except UnknownKind as exc:
            raise SandboxProviderError(400, str(exc)) from None
        settings = _clean_settings(kind, body.get("settings") or {}, (row or {}).get("settings"))
        # Only a kind that authenticates with a key needs one: Docker talks to
        # the local daemon, so its catalog entry requires nothing.
        if "api_key" in kind_spec(kind).required:
            if not settings.get("api_key"):
                settings["api_key"] = self._env_key(base_kind(kind))
            if not settings.get("api_key"):
                raise SandboxProviderError(400, "an API key is required")
        return _KIND_CLASSES[base_kind(kind)](settings, instance_id=self.instance_id)

    def size_default(self, provider: dict | None) -> tuple[int, int]:
        """(vcpu, ram_mb) when a project sets neither: the provider's, else the
        sandbox settings (SANDBOX_VCPU / SANDBOX_RAM_MB)."""
        provider_settings = (provider or {}).get("settings") or {}
        if not provider_settings and (provider or {}).get("id"):
            row = self.store.get_sandbox_provider(provider["id"]) or {}
            provider_settings = row.get("settings") or {}
        sizes = []
        for key, fallback in (("vcpu", self.settings.vcpu), ("ram_mb", self.settings.ram_mb)):
            try:
                value = int(provider_settings.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            sizes.append(value if value > 0 else fallback)
        return sizes[0], sizes[1]

    def env_provider(self) -> SandboxProvider:
        if self._env_provider is None:
            self._env_provider = env_sandbox_provider(self.config,
                                                      instance_id=self.instance_id)
        return self._env_provider

    def enumerable_providers(self) -> list[SandboxProvider]:
        """One live provider per configured account, for the orphan sweep.

        Every stored row, plus the environment-derived E2B provider when it
        has a key, deduplicated by API key: two rows (a custom variant and
        its base) pointing at the same account would otherwise list — and
        terminate — the same sandboxes twice. A kind without a key (Docker)
        is keyed by kind instead: every such row drives the same local daemon.
        """
        providers: list[SandboxProvider] = []
        seen: set[str] = set()
        rows = list(self.list())
        if not rows and self.config.e2b_api_key:
            rows = [{"kind": "e2b", "settings": {"api_key": self.config.e2b_api_key}}]
        for row in rows:
            kind = row.get("kind", "")
            settings = row.get("settings") or {}
            key = (settings.get("api_key") or "").strip() or self._env_key(base_kind(kind))
            try:
                spec = kind_spec(kind)
            except UnknownKind:
                continue
            if "api_key" in spec.required and not key:
                continue
            identity = key or f"{base_kind(kind)}:"
            if identity in seen:
                continue
            seen.add(identity)
            try:
                providers.append(build_provider(
                    {**row, "settings": {**settings, "api_key": key}},
                    instance_id=self.instance_id,
                ))
            except UnknownKind:
                continue
        return providers

    def available(self) -> bool:
        """Whether any provider can actually create a sandbox.

        A stored provider's key falls back to its kind's environment variable
        (a ``settings.api_key`` of "" means "use the env"), and a stored
        E2B provider to ``E2B_API_KEY``. A kind that needs no key at all
        (Docker) always counts: the reconciler has to maintain its sandboxes.
        """
        if self.config.e2b_api_key:
            return True
        for row in self.list():
            kind = row.get("kind", "")
            settings = row.get("settings") or {}
            key = (settings.get("api_key") or "").strip()
            if key or self._env_key(kind):
                return True
            try:
                if not kind_spec(kind).required:
                    return True
            except UnknownKind:
                continue
        return False


def catalog_dicts() -> list[dict]:
    """The verified kinds, as the Web UI's provider form needs them."""
    return catalog()


__all__ = [
    "SandboxProviderError",
    "SandboxProviderService",
    "build_provider",
    "catalog_dicts",
    "env_sandbox_provider",
    "mask_sandbox_provider",
    "resolve_provider_row",
]
