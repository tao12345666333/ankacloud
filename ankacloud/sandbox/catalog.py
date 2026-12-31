"""What every sandbox provider can do, and which settings it takes.

The control plane's runner, reconciler and portal ask a provider for
*capabilities* instead of assuming E2B's: a sandbox runtime that cannot pause
must still work (the reconciler then kills idle sandboxes instead of parking
them), and one that cannot expose ports must say so rather than fail deep
inside a request. ``CATALOG`` is the single place that states, per provider
kind, which capabilities exist and which settings it reads; the Web UI builds
its provider form from it and the runner reads the same settings.

Capabilities are provider-wide. A few are narrower on purpose and noted where
they matter:

- ``shell_sudo``: commands may run as root (E2B and GMI have root by default;
  Luxor, InstaBox and Tensorlake hand out an unprivileged user with
  passwordless sudo).
- ``fs_home``: the files API can write the provider's home directory. Luxor's
  files API is rooted at ``/home/tenki``, so a runtime whose home is
  ``/home/user`` writes its files through a shell instead.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

# Capability -> what the control plane does without it.
CAPABILITIES: dict[str, str] = {
    "pause": "Park idle sandboxes and resume them on the next message. Without it, idle sandboxes are killed and the next message creates a fresh one (the session is restored from the control-plane backup).",
    "files": "Write and read files inside the sandbox (profile push, session backup/restore, file downloads).",
    "fs_home": "Use the files API for the home directory. Without it, those writes go through a shell (requires shell_sudo for root-owned paths).",
    "ports": "Expose a sandbox port as a public URL (the /portal/ proxy).",
    "shell_sudo": "Run commands as root. Without it, setup steps that need root (installing packages, creating the home directory) are unavailable.",
    "exec_env": "Pass extra environment variables per command. Without it, variables are only injected at sandbox creation.",
    "resize": "Change the sandbox's lifetime after creation (the reconciler extends running sandboxes so long turns are not reaped).",
    "sizing": "Size a sandbox per thread (vCPU / RAM) independently of its template or image.",
    "templates": "Start from a named template or image instead of the provider's default base image.",
    "network_rules": "Inject credentials with provider-side network rules (the token never enters the sandbox). Without it, project secrets are passed as environment variables.",
}


@dataclass(frozen=True)
class Setting:
    """One provider-specific setting the Web UI renders in the provider form."""

    key: str
    label: str
    kind: str = "text"  # text | int | bool | select
    default: str = ""
    help: str = ""
    options: tuple[tuple[str, str], ...] = ()  # (value, label) for select
    secret: bool = False
    #: ``settings`` key this one mirrors (the provider row's is_default).
    row_field: str = ""
    #: The provider's own API endpoint (a self-hosted domain, a base URL).
    #: Only a custom variant may set it: a verified kind talks to the official
    #: implementation, so a row of that kind always uses this fixed default.
    endpoint: bool = False

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "default": self.default,
            "help": self.help,
            "options": [{"value": v, "label": lbl} for v, lbl in self.options],
            "secret": self.secret,
            "row_field": self.row_field,
            "endpoint": self.endpoint,
        }


@dataclass(frozen=True)
class SizeBound:
    """A hard bound a project's machine-size field must satisfy.

    Only declared where the provider itself validates the value before it
    creates anything — a bound invented here would reject requests the
    provider would have accepted.
    """

    field: str  # project column this bounds (``ram_mb``)
    minimum: int
    maximum: int
    #: The provider allocates memory in this granularity (MiB). A value that
    #: is not a multiple is rejected at create time, so the control plane
    #: rounds up to it and refuses the rest at save time.
    step: int = 1

    def to_dict(self) -> dict:
        return {"min": self.minimum, "max": self.maximum, "step": self.step}


@dataclass(frozen=True)
class ProviderKind:
    """A sandbox runtime the control plane can drive.

    ``verified`` kinds are the ones this project has exercised end to end
    (create, exec, files, ports, pause-or-kill, a real agent turn). Their form
    asks only for the required settings — the API key — and keeps the rest
    behind an "advanced" disclosure, because a wrong value there is a support
    question, not a normal setup step.

    A custom provider is a user-declared variant of a verified kind. Only
    kinds with ``customizable`` set have one — E2B's API is the de facto
    standard, so a self-hosted E2B exists; Luxor, Runta, GMI, InstaBox,
    Tensorlake, Daytona and KookaBox have no compatible implementation. A custom provider may work
    exactly as the kind it is based on, but it has not been tested here, so the UI says so
    and exposes every setting, including the endpoint (``endpoint``
    settings) a verified row keeps fixed.
    """

    kind: str
    label: str
    capabilities: frozenset[str]
    settings: tuple[Setting, ...]
    default_template: str = ""
    #: Bounds the provider enforces on a project's size override. Empty means
    #: the provider does not check them, so the control plane must not either.
    size_bounds: tuple[SizeBound, ...] = ()
    verified: bool = True
    #: Settings a verified provider still asks for up front (the key).
    required: tuple[str, ...] = ("api_key",)
    #: Whether a ``custom:<kind>`` variant of this kind may exist.
    customizable: bool = False

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "label": self.label,
            "capabilities": sorted(self.capabilities),
            "settings": [s.to_dict() for s in self.settings],
            "default_template": self.default_template,
            "size_bounds": {b.field: b.to_dict() for b in self.size_bounds},
            "verified": self.verified,
            "required": list(self.required),
            "customizable": self.customizable,
            "advanced": [s.key for s in self.settings
                         if s.key not in self.required and not s.row_field],
        }


E2B = ProviderKind(
    kind="e2b",
    label="E2B",
    capabilities=frozenset(
        {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env", "resize", "templates", "network_rules"}
    ),
    default_template="",
    customizable=True,
    settings=(
        Setting("api_key", "API key", secret=True,
                help="E2B API key. Empty falls back to E2B_API_KEY in the control-plane environment."),
        Setting("domain", "Domain", endpoint=True,
                help="Self-hosted E2B domain; empty uses the cloud API."),
        Setting("template", "Template",
                help="Empty: every sandbox starts from E2B's official base template (2 vCPU / 512 MiB) "
                     "and ankaloop is installed at create time (about 10 seconds). A template built with "
                     "deploy/template/build.py fixes the sandbox's vCPU and RAM — the picker shows each "
                     "template's size."),
        Setting("use_custom_template", "Template starts `anka serve` itself", kind="bool", default="0",
                help="Applies only when a template is set. Off: the template is only the image (machine "
                     "size, toolchain) and ankacloud installs and starts ankaloop after create. On: the "
                     "template's start command already runs `anka serve`, so nothing is installed. "
                     "Note that a start command does not receive the sandbox's envs, including its "
                     "ANKA_API_KEY, so such a server comes up without authentication."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

LUXOR = ProviderKind(
    kind="luxor",
    label="Luxor AI Sandbox",
    # No pause: a Luxor session is a full VM and a pause keeps its memory
    # checkpoint, which the reconciler would hold for every idle thread. The
    # session file is backed up to the control plane, so killing an idle
    # sandbox only costs a recreate (and re-running .agents/setup).
    capabilities=frozenset({"files", "ports", "shell_sudo", "exec_env", "resize", "sizing"}),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="Luxor AI API key (lx_...). Empty falls back to LUXOR_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.luxor.ai", endpoint=True),
        Setting("image", "Image", help="Image or template ref; empty uses Luxor's standard base image."),
        Setting("cpu_cores", "Default vCPU", kind="int", default="2",
                help="Used when a project does not set its own."),
        Setting("memory_mb", "Default RAM (MB)", kind="int", default="2048",
                help="Used when a project does not set its own. 2048 (2 vCPU / 2 GiB) runs an "
                     "agent turn fine; a bigger one only pays off for heavy builds."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
    # Luxor's client rejects an out-of-range memory size itself, before it
    # sends a create request, and its error names the SDK field, not the
    # project (tenki_sandbox/_resource_validation.py: MIN_CREATE_MEMORY_MB =
    # 128, MAX_MEMORY_MB = 524288). Declaring the same bounds here lets the
    # save path reject it with the project's setting named instead.
    # 128 MiB is the SDK's floor, but a 128 MiB machine cannot boot the base
    # image (verified: the create times out in terminal state) and memory is
    # allocated in 128 MiB steps — 2050, 2112, 2240 etc. are rejected by the
    # platform even though the SDK accepts any even number. So the declared
    # floor is 256 and the step is 128.
    size_bounds=(SizeBound("ram_mb", 256, 524288, step=128),),
)

RUNTA = ProviderKind(
    kind="runta",
    label="Runta",
    # Pause is declared: a paused runtime keeps its processes (verified: an
    # http.server still answered after pause/resume), and exec while paused
    # fails with 409, so connect() resumes first.
    capabilities=frozenset(
        {"pause", "files", "fs_home", "ports", "shell_sudo", "exec_env",
         "resize", "sizing", "templates"}
    ),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="Runta API key (rt_...). Empty falls back to RUNTA_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.runta.com", endpoint=True),
        Setting("vcpus", "Default vCPU", kind="int", default="2",
                help="Used when a project does not set its own."),
        Setting("memory_mib", "Default RAM (MiB)", kind="int", default="4096",
                help="Used when a project does not set its own."),
        Setting("ingress_ports", "Published ports", default="8080",
                help="Comma-separated ports to publish at create time (Runta fixes ingress "
                     "when the runtime is created). 8080 is always published for the agent."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

GMI = ProviderKind(
    kind="gmi",
    label="GMI Cloud Sandbox",
    # Pause is declared: a paused GMI sandbox keeps its disk and its processes
    # and does not consume runtime (verified: a detached loop kept writing
    # after pause/resume, and /proc/uptime showed no reboot). No ``sizing``:
    # the machine size is fixed by the template's product, and a launch-time
    # product override is rejected in the data center this was verified
    # against ("the specification is fixed by the source artifact").
    capabilities=frozenset({"pause", "files", "ports", "shell_sudo", "exec_env",
                            "resize", "templates"}),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="GMI Cloud API key. Empty falls back to GMI_SANDBOX_API_KEY."),
        Setting("base_url", "API endpoint", default="https://console.gmicloud.ai/api/v2",
                endpoint=True),
        Setting("template", "Template",
                help="Required: the GMI template to launch (its id or name). It fixes the image, "
                     "the data center placement and the machine size, so there is no base-image "
                     "start. An image with ankaloop installed (the `ankaloop` template) starts in "
                     "seconds; any other image gets ankaloop installed at create time."),
        Setting("idc_name", "Data center",
                help="Data center the template lives in, e.g. us-central-iowa16. Empty uses the "
                     "organization's default data center."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
    # There is no base-image launch: without a template there is nothing to
    # start, so the form asks for it next to the key.
    required=("api_key", "template"),
)

INSTABOX = ProviderKind(
    kind="instabox",
    label="InstaBox",
    # Pause is suspend/resume: memory and processes are kept (verified: a
    # background http.server and /proc/uptime survived) and a user-suspended
    # machine must be resumed before exec. A machine pauses on idle too; the
    # adapter renews an activity lease while a turn runs (``resize``). The
    # free plan allows only one machine per account (paused ones count too),
    # so a second thread's create is refused with 429 quota_exceeded.
    capabilities=frozenset({"pause", "files", "fs_home", "ports", "shell_sudo",
                            "exec_env", "resize", "sizing", "templates"}),
    default_template="agent-browser",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="InstaBox API key (ibk_...). Empty falls back to INSTABOX_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.instabox.sh", endpoint=True),
        Setting("template", "Template",
                help="InstaBox template id, e.g. agent-browser (the default), universal, "
                     "minimal or ci. Append @version to pin one."),
        Setting("vcpu", "Default vCPU", kind="int", default="4",
                help="Used when a project does not set its own. Must be a size the workspace's "
                     "plan offers: the free plan allows 4 vCPU / 8192 MB only."),
        Setting("ram_mb", "Default RAM (MB)", kind="int", default="8192",
                help="Used when a project does not set its own (same plan restriction as vCPU)."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

TENSORLAKE = ProviderKind(
    kind="tensorlake",
    label="Tensorlake",
    # Pause is suspend/resume on a named sandbox: memory, filesystem and
    # running processes survive (verified: a background http.server kept
    # serving after suspend/resume). ``timeout_secs`` is an idle threshold, so
    # the adapter keeps the sandbox awake with a proxied call while a turn
    # runs (``resize``). The Free plan allows 1 running sandbox at a time and
    # 1 vCPU / 1 GB; concurrent sandboxes is what the plan limits, not total.
    capabilities=frozenset({"pause", "files", "fs_home", "ports", "shell_sudo",
                            "exec_env", "resize", "sizing", "templates"}),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="Tensorlake API key (tl_apiKey_...). Empty falls back to TENSORLAKE_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.tensorlake.ai", endpoint=True),
        Setting("image", "Image",
                help="Tensorlake sandbox image name. Empty uses the platform's default "
                     "managed image (currently tensorlake/ubuntu-minimal)."),
        Setting("vcpu", "Default vCPU", kind="int", default="1",
                help="Used when a project does not set its own. The Free plan allows 1 vCPU / "
                     "1 GB per sandbox."),
        Setting("ram_mb", "Default RAM (MB)", kind="int", default="1024",
                help="Used when a project does not set its own (1-8 GB per vCPU; the Free plan "
                     "allows 1 vCPU / 1 GB)."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

DAYTONA = ProviderKind(
    kind="daytona",
    label="Daytona",
    # Pause is pause/resume on a persistent sandbox: files, memory and running
    # processes survive (verified: a background http.server kept serving after
    # resume); a paused sandbox must be resumed before exec. The lifetime is a
    # wall-clock timeout with on_timeout=pause, patched by set_timeout while a
    # turn runs (``resize``). Sandboxes are sized per create in CPU cores
    # (1 core = 2 vCPU) and MiB (``sizing``).
    capabilities=frozenset({"pause", "files", "fs_home", "ports", "shell_sudo",
                            "exec_env", "resize", "sizing", "templates"}),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="Daytona API key (dtn_...). Empty falls back to DAYTONA_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.daytona.com", endpoint=True),
        Setting("image", "Image",
                help="Daytona image name or img_... id; empty boots the platform's default "
                     "image (daytona-base today)."),
        Setting("vcpu", "Default vCPU", kind="int", default="2",
                help="Used when a project does not set its own. Daytona sizes in CPU cores "
                     "(1 core = 2 vCPU)."),
        Setting("ram_mb", "Default RAM (MB)", kind="int", default="2048",
                help="Used when a project does not set its own."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

SANDCOVERY = ProviderKind(
    kind="sandcovery",
    label="Sandcovery",
    # Sandcovery is one API over many sandbox providers: a slug such as
    # sandcovery/2x4 routes to the cheapest (or fastest / most reliable)
    # provider and falls back when a create fails. The API offers commands,
    # files, ports, pause/resume and TTL extension; a routed provider that
    # cannot pause answers 422 unsupported. No ``sizing``: the size comes from
    # the slug (``<provider>/<vcpu>x<ramGiB>``), not from create arguments.
    capabilities=frozenset({"pause", "files", "fs_home", "ports", "shell_sudo",
                            "exec_env", "resize", "templates"}),
    default_template="",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="Sandcovery API key (ak_...). Empty falls back to SANDCOVERY_API_KEY."),
        Setting("base_url", "API endpoint", default="https://www.sandcovery.com",
                endpoint=True),
        Setting("slug", "Slug (size and routing)", default="sandcovery/2x4",
                help="Provider and size, e.g. sandcovery/2x4 (auto-route, cheapest), "
                     "sandcovery/2x4:fastest, sandcovery/2x4:most-reliable, or one "
                     "provider such as ec2/2x4. The slug fixes the machine size."),
        Setting("image", "Image",
                help="OCI image reference. Empty uses the routed provider's default image."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

KOOKABOX = ProviderKind(
    kind="kookabox",
    label="KookaBox",
    # Pause keeps memory and processes (verified: ``anka serve`` answered
    # again after pause/start), and a paused box does not count as running. A
    # box sleeps after an hour without use; the adapter runs a command while a
    # turn runs (``resize``). ``shell_sudo`` holds for the default Full Linux
    # box; the adapter drops it for a Light one.
    capabilities=frozenset({"pause", "files", "fs_home", "ports", "shell_sudo",
                            "exec_env", "resize", "sizing", "templates"}),
    default_template="base",
    settings=(
        Setting("api_key", "API key", secret=True,
                help="KookaBox API key. Empty falls back to KOOKABOX_API_KEY."),
        Setting("base_url", "API endpoint", default="https://api.kookabox.dev", endpoint=True),
        Setting("image", "Image",
                help="KookaBox image, e.g. base (the default: Ubuntu with Node.js, Python and "
                     "git) or browser. Append @version to pin one."),
        Setting("isolation", "Kind of box", kind="select", default="microvm",
                options=(("microvm", "Full Linux"), ("gvisor", "Light")),
                help="Full Linux has its own kernel, and sudo, apt and Docker work. Light "
                     "starts faster but has no sudo."),
        Setting("vcpu", "Default vCPU", kind="int", default="1",
                help="Used when a project does not set its own."),
        Setting("ram_mb", "Default RAM (MB)", kind="int", default="1024",
                help="Used when a project does not set its own."),
        Setting("disk_mb", "Disk (MB)", kind="int", default="2048",
                help="A paused box keeps its disk."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
)

#: The agent image the Docker kind starts unless a project or the provider row
#: names another one. Built from deploy/docker/Dockerfile and published on
#: every release.
DOCKER_IMAGE = "ghcr.io/tao12345666333/ankacloud-sandbox:1"

DOCKER = ProviderKind(
    kind="docker",
    label="Local Docker",
    # A local container can pause (the freezer keeps the process tree and its
    # memory, so resume is instant), runs commands as root, takes per-command
    # env vars, and its size is a create flag. No ``ports``: only the agent's
    # own port is reachable from the control plane, and publishing another one
    # means recreating the container. No ``resize``: a container has no expiry
    # (the reconciler's idle pause/kill is its only bound).
    capabilities=frozenset({"pause", "files", "fs_home", "shell_sudo", "exec_env",
                            "sizing", "templates"}),
    default_template=DOCKER_IMAGE,
    settings=(
        Setting("image", "Image", default=DOCKER_IMAGE,
                help="Agent image for sandbox containers. It needs git and either `anka` or "
                     "`uv`; an image with neither gets ankaloop installed on first start."),
        Setting("network", "Docker network",
                help="Network sandbox containers join. Empty uses the control plane's own "
                     "network when it runs in a container (the compose stack), else Docker's "
                     "default bridge."),
        Setting("default", "Default provider", kind="bool", default="0", row_field="is_default",
                help="Used for every sandbox whose project does not pick a provider."),
    ),
    # Nothing to authenticate: it talks to the local Docker daemon.
    required=(),
)

#: The verified kinds a provider row can be based on.
VERIFIED: dict[str, ProviderKind] = {
    k.kind: k for k in (E2B, LUXOR, RUNTA, GMI, INSTABOX, TENSORLAKE, DAYTONA, SANDCOVERY,
                         KOOKABOX, DOCKER)
}

#: Prefix for user-declared kinds: ``custom:<base-kind>``. A row of such a kind
#: runs the base kind's implementation but is never presented as verified.
CUSTOM_PREFIX = "custom:"


class UnknownKind(Exception):
    pass


def base_kind(kind: str) -> str:
    """The verified kind a (possibly custom) kind is implemented by."""
    return kind[len(CUSTOM_PREFIX):] if kind.startswith(CUSTOM_PREFIX) else kind


def is_custom(kind: str) -> bool:
    return kind.startswith(CUSTOM_PREFIX)


def can_customize(kind: str) -> bool:
    """Whether a ``custom:<kind>`` variant of a verified kind may exist."""
    spec = VERIFIED.get(kind)
    return spec is not None and spec.customizable


def kind_spec(kind: str) -> ProviderKind:
    """Spec for a kind, verified or custom.

    A custom kind resolves to its base kind's capabilities and settings, with
    ``verified`` off and every setting exposed (the form shows all of them).
    Only a ``customizable`` base kind has one.
    """
    if is_custom(kind):
        spec = VERIFIED.get(base_kind(kind))
        if spec is None or not spec.customizable:
            raise UnknownKind(f"unknown sandbox provider kind {kind!r}")
        return replace(spec, kind=kind, label=f"{spec.label} (custom)",
                       verified=False, required=())
    spec = VERIFIED.get(kind)
    if spec is None:
        raise UnknownKind(f"unknown sandbox provider kind {kind!r}")
    return spec


def supports(kind: str, capability: str) -> bool:
    try:
        spec = kind_spec(kind)
    except UnknownKind:
        return False
    return capability in spec.capabilities


def catalog() -> list[dict]:
    """The verified kinds, for the Web UI's provider form."""
    return [spec.to_dict() for spec in VERIFIED.values()]
