"""ProjectService: repo + shared env/secrets per project (docs/PROJECTS.md §2).

Validation and error → HTTP status mapping live here so the web routes stay
thin. ``env`` values are stored plaintext in SQLite (§2.3, same trust
boundary as the control plane env file) and always returned masked.
"""

import re
import uuid

from .sandbox.catalog import SizeBound, UnknownKind, kind_spec
from .sandbox.providers import resolve_provider_row
from .store import DuplicateProjectName, ProjectInUse, Store

REPO_URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+?(\.git)?$")


class ProjectError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def validate_repo_url(repo_url: str) -> str:
    if not REPO_URL_RE.match(repo_url or ""):
        raise ProjectError(400, "repo_url must be https://github.com/<owner>/<repo>")
    return repo_url


# §4.1: the GitHub token lives in the control plane env and reaches sandboxes
# only via E2B secret injection. In project env it would be ignored by the
# credential chain *and* injected verbatim into the sandbox environment.
RESERVED_ENV_KEYS = {"GITHUB_TOKEN"}


def validate_env(env: dict | None) -> dict:
    env = env or {}
    bad = sorted(set(env) & RESERVED_ENV_KEYS)
    if bad:
        raise ProjectError(
            400,
            f"{', '.join(bad)} belongs in the control-plane env (/etc/ankacloud/env), "
            "not in a project env: it would be injected verbatim into sandboxes "
            "instead of going through the E2B secret channel",
        )
    return env


COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def validate_color(color: str | None) -> str | None:
    """A project's sidebar color is a plain ``#rrggbb`` (the UI draws it)."""
    if not color:
        return None
    if not COLOR_RE.match(color):
        raise ProjectError(400, "color must be a hex value like #3f6f8a")
    return color.lower()


def mask_env(project: dict) -> dict:
    """Return a copy with env values replaced by their lengths (§2.2)."""
    out = dict(project)
    out["env"] = {k: {"len": len(v)} for k, v in (project.get("env") or {}).items()}
    return out


def project_size_bounds(store: Store, project: dict | None) -> dict[str, SizeBound]:
    """The size bounds the project's sandbox provider enforces, if any.

    Resolved the same way a sandbox is (project → global default → environment,
    ``sandbox/providers.py:resolve_provider_row``), so a project is checked
    against the runtime it will actually run on. An empty mapping means the
    provider either does not size sandboxes (E2B) or does not check the value
    — which means the control plane must not reject it either.
    """
    row = resolve_provider_row(store, project)
    if row is None:
        return {}
    try:
        spec = kind_spec(row["kind"])
    except UnknownKind:
        return {}
    return {b.field: b for b in spec.size_bounds}


def validate_size(bounds: dict[str, SizeBound], field: str, value) -> int | None:
    """Check a submitted size against the provider's declared bound.

    Empty/None stays empty (the default fallback), and a field the provider
    declares no bound for is passed through untouched.
    """
    if value in (None, ""):
        return None
    bound = bounds.get(field)
    if bound is None:
        return value
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ProjectError(
            400, f"{field} must be a whole number of megabytes, got {value!r}"
        ) from None
    if number < bound.minimum or number > bound.maximum:
        unit_hint = ""
        if field == "ram_mb" and 0 < number < bound.minimum:
            unit_hint = (
                " That looks like gigabytes in a megabytes field: pass bytes of RAM as MB, "
                f"so 2 GB is 2048."
            )
        raise ProjectError(
            400,
            f"{field} is {number}, but the sandbox provider accepts "
            f"{bound.minimum}–{bound.maximum} MB.{unit_hint}",
        )
    if bound.step > 1 and number % bound.step:
        raise ProjectError(
            400,
            f"{field} is {number}, but the sandbox provider allocates memory in "
            f"{bound.step} MB steps; use a multiple of {bound.step} "
            f"(the next valid value is {(number // bound.step + 1) * bound.step}).",
        )
    return number


class ProjectService:
    def __init__(self, store: Store) -> None:
        self.store = store

    def create(self, body: dict) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise ProjectError(400, "name is required")
        repo_url = validate_repo_url(body.get("repo_url") or "")
        sandbox_provider_id = self._sandbox_provider_id(body.get("sandbox_provider_id"))
        try:
            return self.store.create_project(
                name=name,
                repo_url=repo_url,
                default_branch=(body.get("default_branch") or "main").strip() or "main",
                template=body.get("template") or None,
                vcpu=body.get("vcpu"),
                # Bounds come from the provider this project resolves to.
                ram_mb=validate_size(
                    project_size_bounds(self.store,
                                        {"sandbox_provider_id": sandbox_provider_id}),
                    "ram_mb", body.get("ram_mb")),
                env=validate_env(body.get("env")),
                github_write=bool(body.get("github_write", True)),
                default_provider_id=self._provider_id(body.get("default_provider_id")),
                sandbox_provider_id=sandbox_provider_id,
                color=validate_color(body.get("color")),
                project_id="p-" + uuid.uuid4().hex[:12],
            )
        except DuplicateProjectName:
            raise ProjectError(409, f"project name {name!r} already exists") from None

    def _provider_id(self, provider_id: str | None) -> str | None:
        """Validate a project's default provider; empty = global default."""
        if not provider_id:
            return None
        if self.store.get_provider(provider_id) is None:
            raise ProjectError(400, f"provider {provider_id!r} not found")
        return provider_id

    def _sandbox_provider_id(self, provider_id: str | None) -> str | None:
        """Validate a project's sandbox provider; empty = global default."""
        if not provider_id:
            return None
        if self.store.get_sandbox_provider(provider_id) is None:
            raise ProjectError(400, f"sandbox provider {provider_id!r} not found")
        return provider_id

    def get(self, project_id: str) -> dict:
        p = self.store.get_project(project_id)
        if p is None:
            raise ProjectError(404, "project not found")
        return p

    def list(self) -> list[dict]:
        return self.store.list_projects()

    def update(self, project_id: str, body: dict) -> dict:
        self.get(project_id)  # 404 when missing
        fields: dict = {}
        if "name" in body:
            name = (body.get("name") or "").strip()
            if not name:
                raise ProjectError(400, "name is required")
            fields["name"] = name
        if "repo_url" in body:
            fields["repo_url"] = validate_repo_url(body["repo_url"])
        if "default_branch" in body:
            fields["default_branch"] = (body.get("default_branch") or "main").strip() or "main"
        for key in ("template", "vcpu"):
            if key in body:
                fields[key] = body[key] or None
        if "github_write" in body:
            fields["github_write"] = bool(body["github_write"])
        if "env" in body:
            fields["env"] = validate_env(body["env"])  # full replacement (§2.2)
        if "default_provider_id" in body:
            fields["default_provider_id"] = self._provider_id(body["default_provider_id"])
        if "sandbox_provider_id" in body:
            fields["sandbox_provider_id"] = self._sandbox_provider_id(body["sandbox_provider_id"])
        if "color" in body:
            fields["color"] = validate_color(body.get("color"))
        if "ram_mb" in body or "sandbox_provider_id" in body:
            # Bound against the provider this project will end up with: the
            # stored row with this update's provider applied, so "" (global
            # default) and a re-pointed project resolve like the next sandbox
            # will. Changing only the provider still has to pass the size it
            # keeps — the new runtime is the one that will reject it.
            target = self.get(project_id)
            if "sandbox_provider_id" in fields:
                target = {**target, "sandbox_provider_id": fields["sandbox_provider_id"]}
            fields["ram_mb"] = validate_size(
                project_size_bounds(self.store, target), "ram_mb",
                body.get("ram_mb") if "ram_mb" in body else target.get("ram_mb"))
        try:
            return self.store.update_project(project_id, **fields)
        except DuplicateProjectName:
            raise ProjectError(409, f"project name {fields.get('name')!r} already exists") from None

    def delete(self, project_id: str) -> None:
        self.get(project_id)  # 404 when missing
        try:
            self.store.delete_project(project_id)
        except ProjectInUse as exc:
            raise ProjectError(409, str(exc)) from None