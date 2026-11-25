"""SkillService: the control plane's skills are files, not rows (docs/SKILLS.md).

A skill is a directory of files under ``ANKACLOUD_CONFIG_DIR/skills/<name>/``
(``SKILL.md`` plus optional ``scripts/``, ``references/``, ``assets/``). The
files are the source of truth: ``memory/profile.py`` ships that directory into
every sandbox, and ankaloop (both the embedded home agent and ``anka serve``)
discovers it with the same ``SkillManager``. So creating a skill writes the
files and nothing else; there is no table to keep in sync.

Validation and error -> HTTP status mapping live here so the web routes and
the home agent's ``save_skill`` tool share one implementation.
"""

import importlib.util
import re
import shutil
import tempfile
from pathlib import Path

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# One skill dir holds instructions plus optional scripts/assets; anything
# bigger is not a skill. Both limits are per request, not per skill.
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 1024 * 1024
MAX_FILES = 64


class SkillError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def validate_skill_name(name: str) -> str:
    """Reject names ankaloop itself would reject, before touching the disk."""
    name = (name or "").strip()
    if not SKILL_NAME_RE.match(name) or "--" in name:
        raise SkillError(
            400,
            "skill name must be lowercase letters, digits and single hyphens "
            "(1-64 chars), e.g. release-notes",
        )
    return name


def _builtin_validator():
    """ankaloop's own ``validate_skill`` (the skill-creator script), loaded by path.

    It lives inside the installed package as a script, not a module, so it is
    loaded from ``BUILTIN_SKILLS_DIR`` instead of imported. Reusing it keeps
    the control plane's idea of a valid skill identical to skill-creator's.
    """
    from ankaloop.builtin_skills import BUILTIN_SKILLS_DIR

    path = Path(BUILTIN_SKILLS_DIR) / "skill-creator" / "scripts" / "validate_skill.py"
    spec = importlib.util.spec_from_file_location("_ankacloud_validate_skill", path)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging issue
        raise SkillError(500, "ankaloop's validate_skill.py is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.validate_skill


def _lint_errors(skill_dir: Path) -> list[str]:
    """Errors from ankaloop's validator plus anything its own parser cannot load.

    ``validate_skill`` only does a line-by-line check of the frontmatter, so a
    value with an unquoted ``: `` (``description: check: reply ...``) passes it
    and then fails ``yaml.safe_load`` inside ``SkillManager`` — a skill that
    saves fine and is silently never offered to any agent. The parse is the
    real contract, so it decides acceptance.
    """
    errors = list(_builtin_validator()(skill_dir))
    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_file():
        from ankaloop.skills import SkillManager

        if SkillManager()._parse_skill_file(skill_md) is None:
            hint = ("SKILL.md frontmatter is not valid YAML (quote values that contain ': ') "
                    "or name/description is missing")
            if not errors:
                errors.append(hint)
            elif not any("frontmatter" in e.lower() or "yaml" in e.lower() for e in errors):
                errors.append(hint)
    return errors


def _clean_relpath(relpath: str) -> Path:
    """A relative path inside the skill dir; no absolute paths, no ``..``."""
    rel = Path((relpath or "").strip())
    if not relpath or rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
        raise SkillError(400, f"invalid skill file path {relpath!r}: use a relative path inside the skill")
    return rel


def mounted_names(available: list[str], bound: list[str] | None, limit: int) -> list[str]:
    """The skills a sandbox may discover for one thread (docs/SKILLS.md §5.6).

    One rule, two consumers: the prompt prefix (``runner._live_skills``) and
    the profile tar (``memory/profile.build_profile_tar``). They have to
    agree — a name in the prefix but not on disk is a skill the agent is told
    to use and cannot read, and a skill on disk but out of the binding is one
    the agent can still discover and auto-trigger.

    An explicit binding is the whole answer (order kept, names that no longer
    exist dropped). Without one, the catalog itself decides: at or below
    ``limit`` every skill mounts, above it none does. Above the limit is not
    a truncated list — a prefix that looks complete while a third of the
    skills are silently missing is worse than an honest empty one, and the
    same holds for the directory.
    """
    live = set(available)
    picked = [n for n in (bound or []) if n]
    if picked:
        return [n for n in picked if n in live]
    if limit > 0 and len(available) <= limit:
        return list(available)
    return []


class SkillService:
    """Read/write/list the skills directory that sandboxes are fed from."""

    def __init__(self, config_dir: str) -> None:
        self.root = Path(config_dir).expanduser() / "skills"

    # -- read ----------------------------------------------------------------

    def list(self) -> "list[dict]":
        """Every skill in the directory, sorted by name.

        Unparseable skills are listed with ``error`` set instead of being
        hidden: ``usable_names()`` leaves them out, so they are never mounted
        into a sandbox and the operator needs to see the reason instead of
        wondering why a skill they added never reaches an agent.
        """
        if not self.root.is_dir():
            return []
        out = []
        for path in sorted(self.root.iterdir(), key=lambda p: p.name):
            # save/delete refuse symlinks; listing must not follow one either,
            # or a link would publish a skill that lives outside the config dir.
            if path.is_symlink() or not path.is_dir():
                continue
            out.append(self._describe(path))
        return out

    def get(self, name: str) -> dict:
        return self._describe(self._skill_dir(validate_skill_name(name), must_exist=True))

    def body(self, name: str) -> str:
        """The raw SKILL.md text (what the web editor shows)."""
        path = self._skill_dir(validate_skill_name(name), must_exist=True) / "SKILL.md"
        return path.read_text(encoding="utf-8")

    def names(self) -> set[str]:
        return {s["name"] for s in self.list() if not s.get("error")}

    def usable_names(self) -> "list[str]":
        """Names of the skills an agent can actually use, sorted (stable prefix)."""
        return [s["name"] for s in self.list() if not s.get("error")]

    # -- write ---------------------------------------------------------------

    def save(self, name: str, files: dict[str, str], *, overwrite: bool = False) -> dict:
        """Write one skill atomically: build in a temp dir, validate, then swap.

        A failed validation must leave whatever was at ``skills/<name>``
        untouched, so nothing is written in place.
        """
        name = validate_skill_name(name)
        if not isinstance(files, dict) or not files:
            raise SkillError(400, "files must be a non-empty object of {relative path: content}")
        if len(files) > MAX_FILES:
            raise SkillError(400, f"a skill may contain at most {MAX_FILES} files")
        if "SKILL.md" not in {_clean_relpath(k).as_posix() for k in files}:
            raise SkillError(400, "files must include SKILL.md")

        target = self._skill_dir(name)
        # A symlinked entry is refused rather than followed: shutil.rmtree
        # raises on it (an unhandled 500), and a dangling one makes exists()
        # False, so the rename below would fail too.
        if target.is_symlink():
            raise SkillError(400, f"skill {name!r} is a symlink; skills must be real directories")
        if target.exists() and not overwrite:
            raise SkillError(409, f"skill {name!r} already exists; pass overwrite to replace it")

        total = 0
        cleaned: dict[Path, str] = {}
        for relpath, content in files.items():
            rel = _clean_relpath(relpath)
            if not isinstance(content, str):
                raise SkillError(400, f"{relpath}: content must be a string")
            size = len(content.encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise SkillError(400, f"{relpath}: {size} bytes exceeds the {MAX_FILE_BYTES} byte limit")
            total += size
            cleaned[rel] = content
        if total > MAX_TOTAL_BYTES:
            raise SkillError(400, f"skill totals {total} bytes; the limit is {MAX_TOTAL_BYTES}")

        self.root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=self.root))
        try:
            skill_dir = staging / name
            for rel, content in cleaned.items():
                path = skill_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            errors = _lint_errors(skill_dir)
            if errors:
                raise SkillError(400, "invalid skill: " + "; ".join(errors))
            if target.exists():
                shutil.rmtree(target)
            skill_dir.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._reload()
        return self.get(name)

    def delete(self, name: str) -> None:
        target = self._skill_dir(validate_skill_name(name), must_exist=True)
        if target.is_symlink():
            raise SkillError(400, f"skill {name!r} is a symlink; skills must be real directories")
        shutil.rmtree(target)
        self._reload()

    # -- internals -----------------------------------------------------------

    def _skill_dir(self, name: str, *, must_exist: bool = False) -> Path:
        path = self.root / name
        if must_exist and not path.is_dir():
            raise SkillError(404, f"skill {name!r} not found")
        return path

    def _describe(self, path: Path) -> dict:
        """Parse one skill dir into the API shape (``location`` is the host path)."""
        from ankaloop.skills import SkillManager

        skill = SkillManager()._parse_skill_file(path / "SKILL.md")
        files = sorted(
            p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()
        ) if path.is_dir() else []
        if skill is None:
            return {"name": path.name, "description": "", "files": files,
                    "error": "SKILL.md is missing or its frontmatter is invalid"}
        return {
            "name": skill.name,
            "description": skill.description,
            "auto_trigger": skill.auto_trigger,
            "parameters": [
                {"name": p.name, "description": p.description, "required": p.required,
                 "default": p.default, "enum": p.enum}
                for p in skill.parameters
            ],
            "triggers": [
                {"command": t.command, "schedule": t.schedule, "event": t.event}
                for t in skill.triggers
            ],
            "files": files,
        }

    def _reload(self) -> None:
        """Re-discover skills in the control plane's own SkillManager.

        ``anka serve`` discovers skills itself (startup + SkillWatcher); this
        is only for the embedded home agent, whose ``SkillManager`` is the
        process-wide singleton. Its skill dir comes from
        ``ankaloop.skills.CONFIG_DIR``, which ``build_app`` points at
        ``ANKACLOUD_CONFIG_DIR``.
        """
        from ankaloop.skills import get_skill_manager

        try:
            get_skill_manager().discover_skills()
        except Exception:  # pragma: no cover - never fail a successful write
            pass
