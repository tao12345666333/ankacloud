"""Profile push: pack control-plane-owned definitions into sandboxes.

The control plane's ANKACLOUD_CONFIG_DIR is the single source of truth for
persona / skills / commands / hooks / agents / AGENTS.md. Sandboxes receive a
read-only copy at create time. The sandbox's own config.toml is NOT taken from
the source dir; it is rendered per thread (see Config.render_sandbox_config_toml).
"""

import io
import logging
import shlex
import tarfile
from collections.abc import Iterable
from pathlib import Path

from ..config import Config

logger = logging.getLogger(__name__)

# Top-level entries copied from the config dir into each sandbox.
PROFILE_ENTRIES = ("SOUL.md", "IDENTITY.md", "AGENTS.md", "skills", "commands", "hooks", "agents")
# Pure push targets: nothing in a sandbox writes them, so a recreated sandbox
# replaces them instead of extracting over the previous sandbox's copy.
REPLACED_DIRS = ("skills", "commands", "hooks", "agents")

TAR_PATH = "/tmp/ankacloud-profile.tar.gz"
CONFIG_DIR_IN_SANDBOX = "/home/user/.config/ankaloop"
CONFIG_TOML_PATH = f"{CONFIG_DIR_IN_SANDBOX}/config.toml"
SKILLS_ENTRY = "skills"


def _add_skills(tar: tarfile.TarFile, root: Path, skill_names: Iterable[str]) -> bool:
    """Add only the named skills, as ``skills/<name>``; True if anything went in.

    The directory entry itself is always written, so the sandbox ends up with
    ``~/.config/ankaloop/skills/`` even when nothing is mounted — a thread that
    mounts no skill should look empty inside the sandbox, not look like a
    failed push. That entry is why the caller can count this as a tar member
    even when ``skill_names`` is empty.

    A name whose directory is gone is skipped: a binding outlives a rename,
    and a tar entry that does not exist cannot be added. Built-in skills live
    inside the ankaloop package, not here, so they are never filtered.
    """
    skills_root = root / SKILLS_ENTRY
    if not skills_root.is_dir() or skills_root.is_symlink():
        return False
    tar.add(skills_root, arcname=SKILLS_ENTRY, recursive=False)
    for name in skill_names:
        path = skills_root / name
        # Same rule as SkillService.list(): a symlinked entry is not a skill.
        if not name or path.is_symlink() or not path.is_dir():
            continue
        tar.add(path, arcname=f"{SKILLS_ENTRY}/{name}")
    return True


def build_profile_tar(config: Config, *, skills: Iterable[str] | None) -> bytes | None:
    """Build a tar.gz of profile entries; None when the source dir is empty.

    ``skills`` is the set of control-plane skills this sandbox may discover
    (``skills.mounted_names``); every other entry is the same for all threads.
    ``None`` pushes the whole directory and is only for callers without a
    thread — the runner always passes a list, so it has no default here.
    """
    root = Path(config.config_dir).expanduser()
    if not root.is_dir():
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        added = 0
        for name in PROFILE_ENTRIES:
            path = root / name
            if not path.exists():
                continue
            if name == SKILLS_ENTRY:
                if _add_skills(tar, root, skills if skills is not None
                               else sorted(p.name for p in path.iterdir())):
                    added += 1
                continue
            tar.add(path, arcname=name)
            added += 1
        if not added:
            return None
    return buf.getvalue()


async def push_profile(sandbox, config: Config, config_toml: str, *,
                       replace: bool = False, skills: Iterable[str] | None = None) -> bool:
    """Write config.toml + profile tar into the sandbox. Returns True if pushed.

    Called once per sandbox, when it is created: profile changes (skills,
    commands, hooks, persona) apply to sandboxes created afterwards, never to
    a running or paused one (docs/SKILLS.md §5.5). ``config_toml`` is the
    thread's rendered sandbox config (resolved provider + thread-scoped
    memory, see Config.render_sandbox_config_toml).

    ``replace`` removes the push-only directories first. It is for a thread
    whose sandbox was lost and recreated: the new sandbox is a creation, so it
    must get the current profile — extracting over whatever a reused path
    still held would bring deleted skills back.

    ``skills`` is the thread's mounted set; see ``build_profile_tar``. A
    sandbox that gets no skill still gets the other profile entries.
    """
    await sandbox.files_write(CONFIG_TOML_PATH, config_toml)
    # The file carries the provider key, MCP server keys and the thread's
    # memory token; files_write leaves it at the umask default (0644).
    await sandbox.run(f"chmod 600 {shlex.quote(CONFIG_TOML_PATH)}", timeout=15)
    tar_bytes = build_profile_tar(config, skills=skills)
    if tar_bytes is None:
        return False
    await sandbox.files_write(TAR_PATH, tar_bytes)
    wipe = (f"rm -rf {' '.join(f'{CONFIG_DIR_IN_SANDBOX}/{name}' for name in REPLACED_DIRS)} && "
            if replace else "")
    code, out, err = await sandbox.run(
        f"mkdir -p {CONFIG_DIR_IN_SANDBOX} && {wipe}"
        f"tar -xzf {TAR_PATH} -C {CONFIG_DIR_IN_SANDBOX} && rm -f {TAR_PATH}",
        timeout=30,
    )
    if code != 0:
        logger.warning("profile extraction failed: %s", err)
        return False
    return True