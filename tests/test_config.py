"""Config.render_sandbox_config_toml: sandbox ankaloop config.toml."""

import tomllib

from ankaloop.config import _decode_chat


def _make_config(tmp_path, monkeypatch, **envs):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    for name, value in envs.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    from ankacloud.config import Config

    return Config()


def test_rendered_sandbox_config_disables_turn_deadline(config):
    """ankaloop defaults turn_deadline_seconds to 900 and cancels any longer
    turn ("Turn reached the 900s cancellation deadline"); the sandbox config
    must disable it so long tasks run to completion."""
    data = tomllib.loads(config.render_sandbox_config_toml())
    assert data["chat"]["turn_deadline_seconds"] == 0
    # And ankaloop actually decodes it as disabled.
    assert _decode_chat(data["chat"]).turn_deadline_seconds == 0.0


def test_rendered_sandbox_config_raises_bash_budget_and_retries(config):
    """ankaloop drops bash after 100 calls per request (agent.py
    DEFAULT_BASH_TOOL_LIMIT) and then forces a final answer, which is what
    truncated a long review mid-task. The sandbox config must carry an
    explicit, larger budget plus a wider provider retry policy instead of
    inheriting the implicit defaults (120s / 2 retries)."""
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml())["chat"])
    assert chat.bash_tool_limit == 500
    assert chat.request_timeout_seconds == 600.0
    assert chat.max_retries == 8
    assert chat.retry_base_delay_seconds == 2.0


def test_sandbox_budget_and_retry_policy_are_configurable(tmp_path, monkeypatch):
    config = _make_config(tmp_path, monkeypatch, SANDBOX_BASH_TOOL_LIMIT="1000",
                          SANDBOX_LLM_REQUEST_TIMEOUT_SECONDS="60",
                          SANDBOX_LLM_MAX_RETRIES="1",
                          SANDBOX_LLM_RETRY_BASE_DELAY_SECONDS="0.25")
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml())["chat"])
    assert (chat.bash_tool_limit, chat.request_timeout_seconds, chat.max_retries) == (1000, 60.0, 1)
    assert chat.retry_base_delay_seconds == 0.25


def test_bash_budget_zero_disables_the_limit(config):
    """ankaloop treats bash_tool_limit <= 0 as "no limit"; 0 must survive
    rendering rather than being dropped back to the implicit 100."""
    config.sandbox_bash_tool_limit = 0
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml())["chat"])
    assert chat.bash_tool_limit == 0


def test_or_url_strips_only_the_chat_completions_suffix(tmp_path, monkeypatch):
    """A gateway need not be rooted at /v1: whatever path precedes
    /chat/completions is the base its /models route hangs off."""
    for url, expected in [
        ("https://gw.example/v1/chat/completions", "https://gw.example/v1"),
        ("https://gw.example/v1/", "https://gw.example/v1"),
        ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1"),
    ]:
        config = _make_config(tmp_path, monkeypatch, OR_URL=url, ANKA_OPENAI_BASE=None)
        assert config.llm_base_url == expected
        assert config.env_provider()["base_url"] == expected


def test_sandbox_envs_defaults_reasoning_effort_to_high(tmp_path, monkeypatch):
    config = _make_config(tmp_path, monkeypatch, ANKA_REASONING_EFFORT=None)
    assert config.sandbox_envs()["ANKA_REASONING_EFFORT"] == "high"


def test_sandbox_envs_forwards_reasoning_effort_override(tmp_path, monkeypatch):
    config = _make_config(tmp_path, monkeypatch, ANKA_REASONING_EFFORT="none")
    assert config.sandbox_envs()["ANKA_REASONING_EFFORT"] == "none"

def test_sandbox_config_points_memory_at_thread_scope(config):
    """With a public URL + memory token, a sandbox's ankaloop memory goes to
    its own thread's scope on the control plane, with a thread-only token."""
    from ankaloop.config import _decode_memory

    config.public_url = "https://anka.example/"
    config.memory_token = "mem-tok"
    memory = _decode_memory(tomllib.loads(config.render_sandbox_config_toml("t-aaaa"))["memory"])
    assert memory.backend == "http"
    assert memory.url == "https://anka.example/api/memory/threads/t-aaaa"
    assert memory.token == config.thread_memory_token("t-aaaa")
    assert memory.token not in ("", "mem-tok", config.thread_memory_token("t-bbbb"))


def test_sandbox_config_keeps_local_memory_without_callback(config):
    config.public_url = "https://anka.example"
    config.memory_token = ""  # never expose an unauthenticated memory API
    assert "memory" not in tomllib.loads(config.render_sandbox_config_toml("t-aaaa"))
    config.memory_token = "mem-tok"
    assert "memory" not in tomllib.loads(config.render_sandbox_config_toml())
    config.public_url = ""  # nowhere for the sandbox to call back to
    assert "memory" not in tomllib.loads(config.render_sandbox_config_toml("t-aaaa"))


def test_sandbox_config_memory_url_overrides_public_url(tmp_path, monkeypatch):
    """ANKACLOUD_MEMORY_PUBLIC_URL, when set, is the URL sandboxes use for the
    memory callback; the Web UI keeps living at ANKACLOUD_PUBLIC_URL (git
    trailer / GitHub OAuth links). Unset, it falls back to public_url."""

    def render(**envs):
        cfg = _make_config(tmp_path, monkeypatch, ANKACLOUD_MEMORY_TOKEN="mem-tok", **envs)
        return cfg.render_sandbox_config_toml("t-aaaa")

    from ankaloop.config import _decode_memory

    # Fallback: MEMORY_PUBLIC_URL unset -> the memory URL is built from PUBLIC_URL.
    toml = tomllib.loads(render(
        ANKACLOUD_PUBLIC_URL="https://anka.internal",
        ANKACLOUD_MEMORY_PUBLIC_URL=None,
    ))
    assert _decode_memory(toml["memory"]).url == "https://anka.internal/api/memory/threads/t-aaaa"

    # Override: UI stays private, only the memory callback is public.
    toml = tomllib.loads(render(
        ANKACLOUD_PUBLIC_URL="https://anka.internal",
        ANKACLOUD_MEMORY_PUBLIC_URL="https://mem.example",
    ))
    memory = _decode_memory(toml["memory"])
    assert memory.url == "https://mem.example/api/memory/threads/t-aaaa"
    assert memory.token != "mem-tok"  # per-thread HMAC, not the master token


def test_memory_url_uses_a_local_providers_view_of_the_control_plane(config):
    """A Docker sandbox reaches the control plane by the host gateway (or the
    control plane's container IP), never by the sandbox's own loopback."""

    class LocalSandbox:
        def control_plane_url(self, port):
            return f"http://host.docker.internal:{port}"

    sandbox = LocalSandbox()
    config.public_url = ""
    assert config.memory_url(sandbox) == "http://host.docker.internal:8000"
    # The host-run local-dev default is loopback, which inside a sandbox is
    # the sandbox itself: the provider's view still wins.
    config.public_url = "http://127.0.0.1:8000"
    assert config.memory_url(sandbox) == "http://host.docker.internal:8000"
    # An explicit memory callback address is deliberate and stays.
    config._memory_public_url = "https://mem.example"
    assert config.memory_url(sandbox) == "https://mem.example"


def test_env_fallback_profile_keeps_api_type_and_model_config(tmp_path, monkeypatch):
    """No provider configured: the env settings become the `default` profile.

    ankaloop copies the active profile over the top-level [chat] fields, so a
    profile without api_type would reset it to None; model_config must have
    model_id == model (else ankaloop drops it) and no model-name provider_id.

    The env fallback sets no limits: the sandbox has no models.dev database,
    so an invented context window would skip compaction and an invented
    max_tokens would be one the provider rejects.
    """
    config = _make_config(tmp_path, monkeypatch, OR_KEY="sk-env", ANKA_API_TYPE="openai_responses",
                          OR_MODEL="openai/gpt-4o", ANKA_CHAT_MODEL=None, ANKA_OPENAI_BASE=None,
                          OR_URL="https://openrouter.ai/api/v1/chat/completions")
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml())["chat"])
    assert chat.api_type == "openai_responses"
    assert (chat.base_url, chat.model) == ("https://openrouter.ai/api/v1", "openai/gpt-4o")
    assert chat.model_config is None
    assert chat.api_key == "sk-env"  # in the profile, not only in OPENAI_API_KEY

    # No key anywhere: nothing is rendered, so the profile stays unauthenticated.
    bare = _make_config(tmp_path, monkeypatch, OR_KEY=None, OR_MODEL="openai/gpt-4o")
    assert "api_key" not in bare.render_sandbox_config_toml()


def test_stored_provider_renders_into_config_and_envs(config):
    provider = {"api_type": "anthropic", "base_url": 'https://gw.example/v1"x', "model": "claude-x",
                "api_key": "sk-provider", "context_window": 200000, "output_limit": 32000}
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml("t-1", provider))["chat"])
    assert (chat.api_type, chat.base_url, chat.model) == ("anthropic", 'https://gw.example/v1"x', "claude-x")
    assert (chat.model_config.model_id, chat.model_config.context_window,
            chat.model_config.output_limit) == ("claude-x", 200000, 32000)
    # The key rides in the profile: ankaloop only reads OPENAI_API_KEY for
    # openai/openai_responses/gmi and raises MissingApiKeyError for the rest.
    assert chat.api_key == "sk-provider"

    envs = config.sandbox_envs(provider)
    assert envs["OPENAI_API_KEY"] == "sk-provider"
    assert (envs["ANKA_API_TYPE"], envs["ANKA_CHAT_MODEL"], envs["ANKA_OPENAI_BASE"]) == (
        "anthropic", "claude-x", 'https://gw.example/v1"x')
    assert envs["ANKA_API_KEY"] != "sk-provider"  # server auth key is separate

    # Empty limits render no model_config at all (ankaloop's own resolution).
    provider.update(context_window=None, output_limit=None)
    text = config.render_sandbox_config_toml(None, provider)
    assert "model_config" not in text
    assert _decode_chat(tomllib.loads(text)["chat"]).model_config is None

    # Reasoning effort: the provider's level rides in the profile, which
    # ankaloop copies over [chat] at load; the env value is only the fallback.
    provider.update(reasoning_effort="low")
    raw = tomllib.loads(config.render_sandbox_config_toml(None, provider))["chat"]
    assert raw["providers"]["default"]["reasoning_effort"] == "low"
    assert _decode_chat(raw).reasoning_effort == "low"
    provider.update(reasoning_effort=None)
    raw = tomllib.loads(config.render_sandbox_config_toml(None, provider))["chat"]
    assert raw["providers"]["default"]["reasoning_effort"] == config.llm_reasoning_effort

    # One limit set: only that one is rendered.
    provider.update(context_window=1048576)
    mc = _decode_chat(tomllib.loads(config.render_sandbox_config_toml(None, provider))["chat"]).model_config
    assert (mc.context_window, mc.output_limit) == (1048576, None)


def test_github_app_private_key_from_file_or_inline(tmp_path, monkeypatch):
    """systemd EnvironmentFiles cannot hold a multi-line PEM, so deploys point
    at a file; an inline value must at least accept escaped newlines."""
    pem = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"
    key_file = tmp_path / "app.pem"
    key_file.write_text(pem)
    config = _make_config(tmp_path, monkeypatch, GITHUB_APP_PRIVATE_KEY_FILE=str(key_file),
                          GITHUB_APP_PRIVATE_KEY=None)
    assert config.github_app_private_key == pem

    config = _make_config(tmp_path, monkeypatch, GITHUB_APP_PRIVATE_KEY_FILE=None,
                          GITHUB_APP_PRIVATE_KEY=pem.replace("\n", "\\n"))
    assert config.github_app_private_key == pem

    # A missing file must not stop the control plane from starting.
    config = _make_config(tmp_path, monkeypatch, GITHUB_APP_PRIVATE_KEY_FILE=str(tmp_path / "nope.pem"))
    assert config.github_app_private_key == ""


def test_turn_stall_window_covers_an_hour_long_turn(tmp_path, monkeypatch):
    """A quiet hour must not be read as a dead turn.

    The frame stream is silent while a long step runs: a tool execution emits
    one frame when it starts and one when it ends, and the sandbox's keepalive
    pings are dropped by ankaloop's HTTP client before they reach the control
    plane. So the silence window is also the long-turn bound, and it must
    match the hour the dropped-stream path allows a turn
    (threads.RECOVER_TIMEOUT_SECONDS) instead of the 1800s that declared a
    working turn stalled.
    """
    from ankacloud.threads import RECOVER_TIMEOUT_SECONDS

    config = _make_config(tmp_path, monkeypatch, TURN_STALL_SECONDS=None,
                          TURN_STALL_RECOVER_SECONDS=None)
    assert config.turn_stall_seconds >= RECOVER_TIMEOUT_SECONDS


def test_deploy_env_example_covers_every_config_variable():
    """CONTRIBUTING: new environment variables must be registered in
    deploy/env.example, which install.sh copies to /etc/ankacloud/env. The
    template has no runtime effect, so nothing else would catch a variable
    that is only reachable by reading config.py."""
    import inspect
    import re
    from pathlib import Path

    from ankacloud import config as config_module

    source = inspect.getsource(config_module)
    used = set(re.findall(r'_(?:env|int_env)\("([A-Z_]+)"', source))
    used |= set(re.findall(r'os\.environ\["([A-Z_]+)"\]', source))
    template = (Path(config_module.__file__).parents[1] / "deploy" / "env.example").read_text()
    documented = set(re.findall(r"^([A-Z_]+)=", template, flags=re.M))

    assert used - documented == set(), "add these to deploy/env.example"


def test_supports_images_renders_model_config_without_limits(config):
    provider = {"api_type": "openai", "base_url": "", "model": "vision-model",
                "api_key": "k", "context_window": None, "output_limit": None,
                "reasoning_effort": "", "supports_images": True}
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml(None, provider))["chat"])
    assert chat.model_config.model_id == "vision-model"
    assert chat.model_config.supports_images is True

    provider["supports_images"] = False
    chat = _decode_chat(tomllib.loads(config.render_sandbox_config_toml(None, provider))["chat"])
    assert chat.model_config.supports_images is False
