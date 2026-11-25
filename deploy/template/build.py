"""Build the E2B sandbox template ankacloud starts its agents from.

**Machine size.** E2B fixes a sandbox's vCPU and RAM when its *template* is
built: the create request (``NewSandboxV2``) has no cpu/memory field, so
``SANDBOX_VCPU`` / ``projects.vcpu`` are recorded but never applied (see
docs/PROJECTS.md §9.1). This script is where the size becomes real —
``--cpu`` / ``--ram-mb`` are the sandbox's actual size, and the default
``ankacloud-v1`` is 2 vCPU / 4 GiB.

**Toolchain, not runtime.** The template installs the developer tools agents
keep needing (git, gh, curl, jq, ripgrep, Go, Python, Node, uv, a C
toolchain) so a sandbox does not install them one by one. It deliberately
does *not* install ankaloop or set a start command: on E2B a template's start
process does not receive the ``envs`` given to ``create`` (verified on this
account), and ankacloud hands each sandbox its own random ``ANKA_API_KEY``
there. A start command that runs ``anka serve`` would therefore come up
unauthenticated. ankacloud keeps installing and starting ankaloop at create
time (``E2BSandboxProvider``'s bootstrap path), now on top of this image.

Skills, ``config.toml`` and memory are pushed per thread at create time and
must not be baked in either (docs/SKILLS.md §11).

Usage (from the repository root, with E2B_API_KEY in the environment)::

    uv run python deploy/template/build.py                 # rebuild ankacloud-v1
    uv run python deploy/template/build.py --cpu 4 --ram-mb 8192 --alias ankacloud-v1-4c8g
    uv run python deploy/template/build.py --dry-run       # print the Dockerfile

Then point ankacloud at the image: ``E2B_TEMPLATE=ankacloud-v1`` (or set the
template on a project). ``E2B_USE_CUSTOM_TEMPLATE`` stays **off**: the
template does not start ``anka serve`` itself, so the create-time bootstrap
still has to run.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

DEFAULT_ALIAS = "ankacloud-v1"
# 2 vCPU / 4 GiB. E2B's base template is 2 vCPU / 512 MiB, which is what a
# sandbox got before this template existed; 512 MiB does not leave room for a
# language toolchain next to an agent turn.
DEFAULT_CPU = 2
DEFAULT_RAM_MB = 4096

# Debian packages: a C toolchain and the CLI staples E2B's base image does not
# ship (git, curl, jq, python3, node, gh are already there — listing them keeps
# the template correct if E2B trims its base image).
APT_PACKAGES = [
    "build-essential", "ca-certificates", "curl", "git", "jq", "ripgrep",
    "unzip", "zip", "less", "procps", "psmisc", "sqlite3", "openssh-client",
    "python3", "python3-venv", "python3-dev", "nodejs", "npm",
]


def _apt_step() -> str:
    return (
        "set -euo pipefail; export DEBIAN_FRONTEND=noninteractive; "
        "apt-get update; "
        "apt-get install -y --no-install-recommends " + " ".join(APT_PACKAGES) + "; "
        "rm -rf /var/lib/apt/lists/*"
    )


def _gh_step() -> str:
    # Debian's bookworm has no ``gh`` package: install it from GitHub's own
    # repository when the base image does not already ship it. The keyring is
    # written before the list file so a failed download does not leave apt
    # pointing at an unsigned repository.
    return (
        "set -euo pipefail; export DEBIAN_FRONTEND=noninteractive; "
        "if ! command -v gh >/dev/null 2>&1; then "
        "mkdir -p -m 755 /etc/apt/keyrings; "
        "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg "
        "-o /etc/apt/keyrings/githubcli-archive-keyring.gpg; "
        "chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg; "
        "echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] "
        "https://cli.github.com/packages stable main' "
        "> /etc/apt/sources.list.d/github-cli.list; "
        "apt-get update; apt-get install -y --no-install-recommends gh; "
        "rm -rf /var/lib/apt/lists/*; fi"
    )


def _uv_step() -> str:
    # uv is per-user (it manages interpreters and venvs under $HOME), so it is
    # installed as ``user`` into ~/.local/bin — the PATH the agent's bash calls
    # get. ankaloop's bootstrap and repos' .agents/setup then find it there.
    return "set -euo pipefail; curl -LsSf https://astral.sh/uv/install.sh | sh"


def _go_step() -> str:
    # Go is a developer tool for the repos agents work on. It goes to
    # /usr/local/go with a PATH entry in /etc/profile.d, system-wide so both
    # root and user see it.
    return (
        "set -euo pipefail; "
        "GO_VERSION=$(curl -fsSL https://go.dev/VERSION?m=text | head -1); "
        "curl -fsSL \"https://go.dev/dl/${GO_VERSION}.linux-amd64.tar.gz\" -o /tmp/go.tar.gz; "
        "rm -rf /usr/local/go; tar -C /usr/local -xzf /tmp/go.tar.gz; rm /tmp/go.tar.gz; "
        "ln -sf /usr/local/go/bin/go /usr/local/bin/go; "
        "ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt; "
        "printf 'export PATH=\"/usr/local/go/bin:$PATH\"\\n' > /etc/profile.d/ankacloud-go.sh"
    )


def _layout_step() -> str:
    # The directories ankacloud writes into: it clones into
    # /home/user/workspace/repo and pushes the per-thread config to
    # ~/.config/ankaloop. Creating them here only saves a few commands per
    # sandbox; nothing is written into them.
    return "set -euo pipefail; mkdir -p /home/user/workspace /home/user/.config/ankaloop"


def build_instructions() -> list[tuple[str, str]]:
    """The image layers, in order, as ``(command, user)``.

    The base image's default user is ``user``, so system installs say
    ``root`` explicitly; uv and the home directories are set up by ``user``.
    """
    return [
        (_apt_step(), "root"),
        (_gh_step(), "root"),
        (_go_step(), "root"),
        (_uv_step(), "user"),
        (_layout_step(), "user"),
    ]


def dockerfile() -> str:
    """The same build as a Dockerfile, for review (``--dry-run``)."""
    lines = ["FROM e2bdev/base", ""]
    for step, user in build_instructions():
        lines += [f"RUN {step}" + (f"  # as {user}" if user != "root" else ""), ""]
    return "\n".join(lines)


async def build(alias: str, cpu: int, ram_mb: int) -> None:
    from e2b import AsyncTemplate

    template = AsyncTemplate().from_base_image()
    for step, user in build_instructions():
        template = template.run_cmd(step, user=user)

    def log(entry) -> None:
        if entry.level != "debug":
            print(f"[{entry.level}] {entry.message.rstrip()}", flush=True)

    print(f"building {alias}: {cpu} vCPU / {ram_mb} MiB", flush=True)
    info = await AsyncTemplate.build(
        template, alias=alias, cpu_count=cpu, memory_mb=ram_mb, on_build_logs=log
    )
    print(f"built {info.name} (template_id={info.template_id})", flush=True)
    print(f"use it with: E2B_TEMPLATE={info.name}  (leave E2B_USE_CUSTOM_TEMPLATE off)",
          flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--alias", default=DEFAULT_ALIAS, help="template name (default: %(default)s)")
    parser.add_argument("--cpu", type=int, default=DEFAULT_CPU, help="vCPU (default: %(default)s)")
    parser.add_argument("--ram-mb", type=int, default=DEFAULT_RAM_MB,
                        help="memory in MiB (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="print the Dockerfile and exit")
    args = parser.parse_args(argv)

    if args.dry_run:
        print(dockerfile())
        return 0
    if args.cpu < 1 or args.ram_mb < 512:
        parser.error("E2B templates need at least 1 vCPU and 512 MiB")
    asyncio.run(build(args.alias, args.cpu, args.ram_mb))
    return 0


if __name__ == "__main__":
    sys.exit(main())
