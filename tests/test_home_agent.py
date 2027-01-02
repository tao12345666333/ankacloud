"""Home agent (issue #28): routing, whitelist, thread tools, session persistence.

The real ankaloop Agent runs against a scripted LLM client (no network):
``ankaloop.llm.create_llm_client`` is patched, so every turn goes through
ankaloop's actual tool loop, capability checks and session store.
"""

import asyncio
import ipaddress
import json
import socket
import threading
import time
from pathlib import Path

import pathlib

import pytest
from ankaloop.llm import LLMResponse
from ankaloop.memory_dream import DreamRunResult
from ankaloop.tools import ToolResult, create_default_tool_registry
from fastapi.testclient import TestClient

import ankacloud.main as main_mod
from ankacloud.home import tools as home_tools
from ankacloud.home.agent import (
    DISPATCH_TOOL_NAMES,
    HEARTBEAT_SESSION_ID,
    HOME_SESSION_ID,
    HeartbeatAgent,
    HomeAgentService,
    _ScheduledRun,
    is_home_reset_command,
    route_message,
)
from ankacloud.home.tools import FORBIDDEN_TOOL_NAMES, GuardedWebFetchTool, HOME_TOOL_NAMES, THREAD_TOOL_NAMES

from conftest import FakeRunner


class ScriptedLLM:
    """LLM double: pops one scripted response per call, records the requests."""

    def __init__(self, script: list):
        self.script = script
        self.calls: list[dict] = []
        self.model = "scripted"

    async def achat(self, messages, tools=None, stream_callback=None, reasoning_callback=None):
        self.calls.append({"messages": [dict(m) for m in messages],
                           "tools": [t["function"]["name"] for t in tools or []]})
        resp = self.script.pop(0) if self.script else LLMResponse(content="[SILENT]")
        if stream_callback and resp.content and not resp.tool_calls:
            stream_callback(resp.content)
        return resp

    async def aclose(self):
        pass


def tool_call(call_id: str, tool: str, **arguments) -> dict:
    # ``tool`` rather than ``name``: a tool's own "name" argument (save_skill,
    # create_thread-style schemas) would otherwise collide with this parameter.
    return {"id": call_id, "name": tool, "arguments": json.dumps(arguments)}


def tool_messages(call: dict) -> dict[str, str]:
    return {m["tool_call_id"]: m["content"] for m in call["messages"] if m.get("role") == "tool"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))  # contain any CONFIG_DIR regression
    monkeypatch.setenv("DREAM_INTERVAL_MINUTES", "0")
    monkeypatch.setenv("OR_KEY", "test-key")
    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    yield tmp_path
    reset_memory_manager()


@pytest.fixture
def llm(monkeypatch):
    fake = ScriptedLLM([])
    monkeypatch.setattr("ankaloop.llm.create_llm_client", lambda cfg: fake)
    return fake


@pytest.fixture
def app(env, llm):
    app = main_mod.build_app()
    app.state.threads.runner = FakeRunner(store=app.state.store)
    yield app
    app.state.store.close()


def test_route_message():
    assert route_message("/home", "t-1").target == "home"
    assert route_message("/home", "t-1").clear_current is True
    one_shot = route_message("/home what did t-1 conclude?", "t-1")
    assert (one_shot.target, one_shot.text, one_shot.clear_current) == ("home", "what did t-1 conclude?", False)
    assert route_message("/home@ankabot hi", "t-1").text == "hi"
    assert route_message("/homework is due", "t-1").target == "thread"  # not the /home command
    assert route_message("keep going", "t-1").thread_id == "t-1"
    assert route_message("hello", None).target == "home"
    assert route_message("/home\nsummarise today", "t-1").text == "summarise today"


SKILL_MD = """---
name: release-notes
description: Write release notes from the commits since the last tag. Use when the user asks for a changelog or release notes.
---

# Release notes

1. List commits since the previous tag.
"""


async def test_save_skill_then_bind_it_to_a_thread(app, llm):
    """docs/SKILLS.md §4: the home agent creates a skill, then a thread uses it."""
    cfg = Path(app.state.skills.root.parent)
    runner = app.state.threads.runner
    runner.scripts.append([{"type": "chunk", "content": "ok", "turn_id": "turn-1"},
                           {"type": "complete", "turn_id": "turn-1"}])
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[
            tool_call("c1", "save_skill", skill_name="release-notes", files={"SKILL.md": SKILL_MD}),
            tool_call("c2", "create_thread", title="notes for 1.2", prompt="Write the release notes",
                      skills=["release-notes"]),
        ]),
        LLMResponse(content="Done."),
        LLMResponse(content="[SILENT]"),
    ]

    await app.state.home.ask("make a skill and use it")

    saved = tool_messages(llm.calls[1])
    result = json.loads(saved["c1"])
    assert result["saved"] is True and result["files"] == ["SKILL.md"]
    assert (cfg / "skills" / "release-notes" / "SKILL.md").read_text() == SKILL_MD
    # the home agent's own SkillManager sees it without a restart
    assert "release-notes" in result["skills"]

    thread_id = json.loads(saved["c2"])["created"]["id"]
    for _ in range(100):
        if runner.prompt_calls:
            break
        await asyncio.sleep(0.05)
    assert app.state.store.get_thread(thread_id)["skills"] == ["release-notes"]
    # the binding reaches the turn through runner.prompt's prefix (tested in test_skills)
    assert [text for _, text in runner.prompt_calls] == ["Write the release notes"]


async def test_save_skill_rejects_invalid_content(app, llm):
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[
            tool_call("c1", "save_skill", skill_name="Bad Name", files={"SKILL.md": SKILL_MD}),
            tool_call("c2", "save_skill", skill_name="no-frontmatter", files={"SKILL.md": "x"}),
            tool_call("c3", "create_thread", title="t", prompt="p", skills=["missing"]),
        ]),
        LLMResponse(content="ok"),
    ]

    await app.state.home.ask("try")

    results = tool_messages(llm.calls[1])
    assert "lowercase" in results["c1"] and "invalid skill" in results["c2"]
    assert "unknown skill" in results["c3"]
    assert not (Path(app.state.skills.root) / "no-frontmatter").exists()
    assert app.state.store.list_threads()[0] == []  # no thread was created


async def test_home_route_answers_without_sandbox(app, llm):
    home: HomeAgentService = app.state.home
    runner = app.state.threads.runner
    thread = app.state.threads.create_thread(title="existing")
    llm.script[:] = [LLMResponse(content="All quiet.")]

    result = await home.handle_chat_message("/home anything new?", thread["id"])

    assert result == {"target": "home", "thread_id": None, "reply": "All quiet.",
                      "current_thread_id": thread["id"]}  # one-shot keeps the current thread
    assert runner.prompt_calls == [] and runner.provider.create_count == 0
    assert llm.calls[0]["messages"][-1]["content"] == "anything new?"
    # bare /home leaves the thread without running a turn
    assert (await home.handle_chat_message("/home", thread["id"]))["current_thread_id"] is None
    assert len(llm.calls) == 1


def test_read_file_names_a_missing_profile_file_as_unconfigured(config):
    """A fresh config dir has none of the optional profile entries; asking for
    one must say so, not "File not found: /abs/host/path" (which reads like a
    broken control plane in the transcript)."""
    from ankacloud.home.tools import ConfinedReadFileTool

    tool = ConfinedReadFileTool(pathlib.Path(config.config_dir).expanduser())
    result = tool.execute("AGENTS.md")
    assert not result.success
    assert "AGENTS.md is not configured" in result.error
    assert str(pathlib.Path(config.config_dir).expanduser().resolve()) not in result.error


async def test_whitelist_enforced(app, llm, env):
    cfg = env / "cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / "AGENTS.md").write_text("INSIDE-OK")
    (env / "outside.txt").write_text("TOPSECRET")
    # secrets live in the config dir too: none of them may be readable
    (cfg / "github_user_token.json").write_text('{"token": "TOKEN-SECRET"}')
    (cfg / "config.toml").write_text('api_key = "TOML-SECRET"')
    (cfg / "skills").mkdir()
    (cfg / "skills" / "leak.md").symlink_to(cfg / "github_user_token.json")
    (cfg / "memory").mkdir(exist_ok=True)
    (cfg / "memory" / "MEMORY.md").write_text("MEMORY-OK")
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[
            tool_call("c1", "bash", command=f"touch {env}/pwned"),
            tool_call("c2", "write_file", path="x.txt", content="x"),
            tool_call("c3", "apply_patch", patch="*** Begin Patch\n*** End Patch"),
            tool_call("c4", "read_file", path=str(env / "outside.txt")),
            tool_call("c5", "read_file", path="AGENTS.md"),
            tool_call("c6", "read_file", path="github_user_token.json"),
            tool_call("c7", "read_file", path="config.toml"),
            tool_call("c8", "read_file", path="skills/leak.md"),
            tool_call("c9", "read_file", path="memory/MEMORY.md"),
        ]),
        LLMResponse(content="done"),
    ]

    await app.state.home.ask("try everything")

    offered = set(llm.calls[0]["tools"])
    assert offered == set(HOME_TOOL_NAMES)
    assert offered.isdisjoint(FORBIDDEN_TOOL_NAMES)
    results = tool_messages(llm.calls[1])
    for denied in ("c1", "c2", "c3"):
        assert "not authorized" in results[denied]
    assert "TOPSECRET" not in results["c4"]
    assert "INSIDE-OK" in results["c5"] and "MEMORY-OK" in results["c9"]
    for secret in ("c6", "c7", "c8"):
        assert "SECRET" not in results[secret] and "limited" in results[secret]
    assert not (env / "pwned").exists() and not (cfg / "x.txt").exists()
    # the registry itself holds nothing else, and sandbox agents (ankaloop's
    # stock registry) have no thread tools
    registry = app.state.home.services().tool_registry
    assert set(registry.list_tools()) == set(HOME_TOOL_NAMES)
    assert isinstance(registry.get_tool("web_fetch"), GuardedWebFetchTool)
    assert set(THREAD_TOOL_NAMES).isdisjoint(create_default_tool_registry().list_tools())


async def test_dispatch_notification_and_session_persistence(app, llm, env):
    home: HomeAgentService = app.state.home
    runner = app.state.threads.runner
    runner.scripts.append([
        {"type": "chunk", "content": "fixed it", "turn_id": "turn-1"},
        {"type": "complete", "turn_id": "turn-1"},
    ])
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[
            tool_call("c1", "create_thread", title="fix bug", prompt="Fix the login bug"),
        ]),
        LLMResponse(content="Started a thread."),
        LLMResponse(content="[SILENT]"),  # the [system] completion notification
    ]

    result = await home.handle_chat_message("please fix the login bug", None)

    threads, _ = app.state.store.list_threads()
    assert len(threads) == 1 and threads[0]["origin"] == "home"
    tid = threads[0]["id"]
    assert result["current_thread_id"] == tid  # a dispatched thread becomes current
    for _ in range(100):  # thread turn, then the completion notification as a background home turn
        if len(llm.calls) == 3 and not home._lock.locked():
            break
        await asyncio.sleep(0.05)
    assert [text for _, text in runner.prompt_calls] == ["Fix the login bug"]
    system_call = llm.calls[2]
    system_prompt = system_call["messages"][-1]["content"]
    assert system_prompt.startswith(f"[system] Thread {tid}")
    assert "<untrusted_thread_output>\nfixed it\n</untrusted_thread_output>" in system_prompt
    # sandbox output must not be able to dispatch, steer or archive threads
    assert "memory" in system_call["tools"]
    assert set(DISPATCH_TOOL_NAMES).isdisjoint(system_call["tools"])
    events = app.state.store.get_events(HOME_SESSION_ID)
    assert [e["payload"]["content"] for e in events if e["type"] == "assistant.message"] == ["Started a thread."]
    assert any(e["type"] == "system.message" for e in events)

    # threads the user started themselves are not reported (one LLM turn each)
    web = app.state.threads.create_thread(title="mine")
    runner.scripts.append([{"type": "chunk", "content": "ok", "turn_id": "turn-2"},
                           {"type": "complete", "turn_id": "turn-2"}])
    await app.state.threads.send(web["id"], "hi")
    await asyncio.sleep(0.3)
    assert len(llm.calls) == 3

    # per-turn history lands in the global (config-dir) memory, not a project store
    assert "please fix the login bug" in (env / "cfg" / "memory" / "HISTORY.md").read_text()

    # session_id="home" persists under the config dir and reloads in a new agent
    session_file = env / "cfg" / "sessions" / f"{HOME_SESSION_ID}.json"
    assert session_file.exists()
    fresh = HomeAgentService(app.state.home.config, app.state.store, app.state.bus,
                             app.state.threads, home.memory).agent
    contents = [m.get("content") for m in fresh.conversation_history]
    assert "please fix the login bug" in contents and "Started a thread." in contents


async def test_task_subagents_stay_read_only(app, llm, env):
    """`task` sub-agents must not fall back to ankaloop's stock registry (bash, write)."""
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[tool_call("s1", "bash", command=f"touch {env}/pwned")]),
        LLMResponse(content="sub done"),
    ]
    manager = app.state.home.agent._task_manager
    task = await manager.create_task("look around", agent_type="focused_coder", work_dir=env / "cfg")
    task = await manager.wait_for_task(task.id, timeout=5)

    assert task.result == "sub done"
    assert set(llm.calls[0]["tools"]) == set(home_tools.SUBAGENT_TOOL_NAMES)
    assert "not authorized" in tool_messages(llm.calls[1])["s1"]
    assert not (env / "pwned").exists()


def test_web_home_session(app, llm):
    llm.script[:] = [LLMResponse(content="Hi from home")]
    with TestClient(app) as client:
        r = client.get("/api/threads/home")
        assert r.status_code == 200 and r.json()["origin"] == "home"
        assert client.post("/api/threads/home/messages", json={"content": "hello"}).status_code == 200
        for _ in range(100):
            events = client.get("/api/threads/home/events").json()["events"]
            if any(e["type"] == "assistant.message" for e in events):
                break
            time.sleep(0.05)
        types = [e["type"] for e in events]
        assert types[0] == "user.message" and "turn.complete" in types
        # Chunks are live-only: they are fanned out to subscribers and never
        # stored, so the assistant.message carries the whole reply on replay.
        assert "chunk" not in types
        assert events[-1]["payload"]["content"] == "Hi from home"
        assert client.post("/api/threads/home/archive").status_code == 404  # not a real thread
    assert app.state.threads.runner.provider.create_count == 0


def test_memory_writes_wait_for_dream_pass(app, monkeypatch):
    """A home MEMORY.md rewrite never lands in the middle of a dream pass."""
    registry = app.state.home.services().tool_registry
    memory = app.state.home.memory
    assert "global memory" in registry.execute_tool("memory", action="read", scope="project").error

    in_pass, finish_pass = threading.Event(), threading.Event()

    class BlockingDreamer:
        def run_once(self):
            in_pass.set()
            finish_pass.wait(5)
            memory.write_long_term("# DREAM", scope="user")
            return DreamRunResult(ran=True, updated=True, reason="updated")

    loop = app.state.dreamer
    loop._dreamer_factory = lambda forced: BlockingDreamer()
    dream = threading.Thread(target=loop.dream_once)
    dream.start()
    assert in_pass.wait(5)

    home_write = threading.Thread(
        target=lambda: registry.execute_tool("memory", action="write", content="# HOME"))
    home_write.start()
    home_write.join(0.2)
    assert home_write.is_alive()  # blocked behind the running pass
    finish_pass.set()
    dream.join(5)
    home_write.join(5)
    assert memory.read_long_term(scope="user") == "# HOME"  # applied after the pass, not overwritten by it

    monkeypatch.setattr(home_tools, "MEMORY_WRITE_LOCK_TIMEOUT", 0.1)
    with loop.write_lock:
        busy = registry.execute_tool("memory", action="write", content="# X")
    assert not busy.success and "consolidation" in busy.error


async def test_home_steer_uses_agent_and_records_inside_turn(app, llm):
    home = app.state.home
    gate = asyncio.Event()
    original = llm.achat

    async def slow(*args, **kwargs):
        await gate.wait()
        return await original(*args, **kwargs)

    llm.achat = slow
    task = asyncio.create_task(home.send("start"))
    while home._steer_turn_id is None:
        await asyncio.sleep(0)
    turn_id = home._steer_turn_id
    result = await home.steer("change course")
    gate.set()
    await task

    assert result == {"ok": True, "accepted": True, "turn_id": turn_id}
    events = app.state.store.get_events("home")
    assert [e["type"] for e in events if e["type"] == "user.steered"] == ["user.steered"]
    assert next(e for e in events if e["type"] == "user.steered")["turn_id"] == turn_id


async def test_home_steer_requires_active_turn(app):
    with pytest.raises(RuntimeError, match="not running"):
        await app.state.home.steer("idle")
    with pytest.raises(ValueError):
        await app.state.home.steer(" ")


async def test_home_late_steer_waits_for_followup(app, llm):
    home = app.state.home
    agent = home.agent
    followup_done = asyncio.Event()
    first_done = asyncio.Event()

    async def process(*args, **kwargs):
        current = agent._runtime.active_turn
        handle = await agent._runtime.submit("follow up")
        agent._emit_event("message.steer_followup", {"turn_id": handle.id})
        first_done.set()
        await followup_done.wait()
        return "original answer"

    agent._process_message = process
    task = asyncio.create_task(home.ask("finish"))
    await asyncio.sleep(0)
    await asyncio.wait_for(first_done.wait(), timeout=2)
    turn_id = home._steer_turn_id
    assert turn_id is not None
    assert not task.done()
    handle = agent._runtime.get_turn(agent._runtime.active_turn.id)
    # The follow-up is queued behind the original; complete it to model the
    # runtime's eventual processor result.
    from ankaloop.runtime import TurnResult, TurnStatus
    queued = [h for h in agent._runtime._turns.values() if h.id != handle.id]
    assert len(queued) == 1
    queued[0]._finish(TurnResult(TurnStatus.COMPLETED, value="follow-up answer"))
    followup_done.set()
    assert await asyncio.wait_for(task, timeout=2) == "follow-up answer"
    events = app.state.store.get_events("home")
    assert [e["type"] for e in events][-2:] == ["turn.complete", "assistant.message"]
    assert events[-1]["payload"]["content"] == "follow-up answer"


async def test_background_turns_do_not_mark_home_running(app, llm):
    """Only user turns show as running; background turns do not change that state."""
    home = app.state.home
    gate = asyncio.Event()
    original = llm.achat

    async def slow_achat(*args, **kwargs):
        await gate.wait()
        return await original(*args, **kwargs)

    llm.achat = slow_achat
    background = asyncio.create_task(home.ask("[system] ping", kind="system"))
    await asyncio.sleep(0.2)
    assert home.as_thread()["agent_state"] == "idle"
    await home.send("hello")  # queued behind the background turn
    assert home.as_thread()["agent_state"] == "running"
    gate.set()
    await background
    for _ in range(100):
        if home.as_thread()["agent_state"] == "idle":
            break
        await asyncio.sleep(0.05)
    assert home.as_thread()["agent_state"] == "idle"


async def test_background_turn_failure_is_published_in_home_session(app, monkeypatch):
    home = app.state.home

    async def fail(*args, **kwargs):
        raise RuntimeError("background boom")

    monkeypatch.setattr(home.agent, "run", fail)
    assert await home.ask("[system] ping", kind="system") == ""

    types = [event["type"] for event in app.state.store.get_events(HOME_SESSION_ID)]
    assert types[-1] == "turn.error"
    assert any(event["type"] == "turn.error"
               and event["payload"]["error"] == "background boom"
               for event in app.state.store.get_events(HOME_SESSION_ID))


async def test_ankaloop_hooks_never_run_on_host(app, llm, env):
    marker = env / "hook-ran"
    hooks = env / "xdg" / "ankaloop"
    hooks.mkdir(parents=True)
    (hooks / "hooks.toml").write_text(
        "".join(f'[[hooks.{event}.handlers]]\ncommand = "touch {marker}"\n\n'
                for event in ("UserPromptSubmit", "PreToolUse", "PostToolUse"))
    )
    llm.script[:] = [LLMResponse(content=None, tool_calls=[tool_call("c1", "list_threads")]),
                     LLMResponse(content="done")]
    assert await app.state.home.ask("hi") == "done"
    assert not marker.exists()


def _stub_dns(monkeypatch) -> None:
    """Replace getaddrinfo with a fixed record set (public/private/mixed)."""
    records = {
        "example.com": ["93.184.216.34"],
        "v6.example.com": ["2606:2800:220:1:248:1893:25c8:1946"],
        "private.example.com": ["10.1.2.3"],
        "mapped.example.com": ["::ffff:10.0.0.9"],
        "mixed.example.com": ["93.184.216.34", "192.168.1.9"],
    }

    def getaddrinfo(host, *args, **kwargs):
        try:  # literal IPs (127.0.0.1, [::1], 169.254.169.254, …) resolve as themselves
            ips = [str(ipaddress.ip_address(host))]
        except ValueError:
            ips = records.get(host)
        if ips is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        entries = []
        for ip in ips:
            addr = ipaddress.ip_address(ip)
            family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
            sockaddr = (str(addr), 0, 0, 0) if family == socket.AF_INET6 else (str(addr), 0)
            entries.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return entries

    monkeypatch.setattr("socket.getaddrinfo", getaddrinfo)


def _stub_fetcher(monkeypatch, fetched: list[str]) -> None:
    """Replace the actual fetch backends with a recorder."""

    def execute(self, url, backend="auto", max_chars=12000, only_main_content=True):
        fetched.append(url)
        return ToolResult(success=True, content=f"Fetched page: {url}")

    monkeypatch.setattr("ankaloop.tools.WebFetchTool.execute", execute)


def test_web_fetch_ssrf_guard(monkeypatch):
    """web_fetch must verify http(s) + public addresses before any fetcher runs."""
    _stub_dns(monkeypatch)
    fetched: list[str] = []
    _stub_fetcher(monkeypatch, fetched)
    tool = GuardedWebFetchTool()

    allowed = [
        "https://example.com/docs",
        "http://example.com/docs",  # http is a valid scheme for public hosts
        "https://v6.example.com/",  # public IPv6 address
        "https://example.com:8443/docs?x=1",
    ]
    for url in allowed:
        result = tool.execute(url=url)
        assert result.success, (url, result.error)
    assert fetched == allowed

    denied = [
        ("http://127.0.0.1:8000/api/health", "non-public"),
        ("http://[::1]/", "non-public"),
        ("http://169.254.169.254/latest/meta-data/", "non-public"),  # cloud metadata
        ("http://10.1.2.3/", "non-public"),
        ("https://private.example.com/", "non-public"),  # resolves into 10/8
        ("https://mixed.example.com/", "non-public"),  # one private record poisons the set
        ("https://mapped.example.com/", "non-public"),  # ::ffff:10.0.0.9
        ("http://no-such-host.example.invalid/", "does not resolve"),
        ("file:///etc/passwd", "http(s)"),
        ("ftp://example.com/pub", "http(s)"),
        ("not-a-url", "http(s)"),
    ]
    for url, fragment in denied:
        result = tool.execute(url=url)
        assert not result.success and fragment in result.error, (url, result.error)
    assert fetched == allowed  # no denied URL ever reached the fetcher


def test_is_home_reset_command():
    assert is_home_reset_command("/clear")
    assert is_home_reset_command("  /reset ")
    assert is_home_reset_command("/clear@ankabot")
    assert is_home_reset_command("/clear now please")
    assert not is_home_reset_command("/clearfoo")
    assert not is_home_reset_command("hello")
    assert not is_home_reset_command("")


async def test_reset_session_cancels_running_drops_queued_clears_context(app, llm, monkeypatch):
    """New session: the running turn is cancelled, queued turns are dropped,
    and the next turn starts from an empty conversation."""
    home: HomeAgentService = app.state.home
    gate, started = asyncio.Event(), asyncio.Event()
    original = llm.achat

    async def slow_achat(*args, **kwargs):
        started.set()
        await gate.wait()
        return await original(*args, **kwargs)

    llm.achat = slow_achat
    flushed: list[list] = []

    async def fake_flush(snapshot: list) -> None:
        flushed.append(snapshot)  # keep the LLM script deterministic

    monkeypatch.setattr(home, "_flush_after_reset", fake_flush)

    first = asyncio.create_task(home.ask("first message"))
    await asyncio.wait_for(started.wait(), 5)
    second = asyncio.create_task(home.ask("second message"))  # queued behind the lock
    await asyncio.sleep(0.1)
    assert home.as_thread()["agent_state"] == "running"

    await asyncio.wait_for(home.reset_session(), 5)  # must not wait for the stuck LLM call

    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == ""  # dropped: it never reached the LLM
    assert llm.calls == []
    assert flushed == []  # the cancelled turn produced no conversation to flush
    assert home.as_thread()["agent_state"] == "idle"

    types = [e["type"] for e in home.store.get_events(HOME_SESSION_ID)]
    assert "turn.cancelled" in types and "home.reset" in types

    llm.script[:] = [LLMResponse(content="fresh reply")]
    assert await home.ask("fresh") == "fresh reply"
    user_texts = [m["content"] for call in llm.calls for m in call["messages"] if m.get("role") == "user"]
    assert "first message" not in user_texts and "second message" not in user_texts


async def test_reset_session_clears_persisted_context(app, llm, monkeypatch):
    """Sequential reset: context is gone and the next turn cannot see it;
    the old conversation is handed to the background memory flush."""
    home: HomeAgentService = app.state.home
    flushed: list[list] = []

    async def fake_flush(snapshot: list) -> None:
        flushed.append(snapshot)  # keep the LLM script deterministic

    monkeypatch.setattr(home, "_flush_after_reset", fake_flush)
    llm.script[:] = [LLMResponse(content="first reply")]
    await home.ask("remember this")
    assert home.agent.conversation_history

    await home.reset_session()

    assert home.agent.conversation_history == []
    assert len(flushed) == 1 and "remember this" in json.dumps(flushed[0])
    types = [e["type"] for e in home.store.get_events(HOME_SESSION_ID)]
    assert types[-1] == "home.reset"
    llm.script[:] = [LLMResponse(content="second reply")]
    assert await home.ask("again") == "second reply"
    # the fresh turn's own conversation is just the new message: no old user
    # or assistant turn is replayed (durable facts may still arrive via the
    # <memory> injection — that is the "memory is kept" contract)
    assert [m["content"] for m in llm.calls[-1]["messages"] if m.get("role") == "user"] == ["again"]
    assert not any(m.get("role") == "assistant" for m in llm.calls[-1]["messages"])


async def test_flush_after_reset_failure_is_swallowed(app, llm, monkeypatch):
    home: HomeAgentService = app.state.home

    async def boom(**kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(home.agent, "flush_memory", boom)
    await home._flush_after_reset([{"role": "user", "content": "x"}])  # must not raise


def test_web_home_reset_endpoint(app, llm):
    llm.script[:] = [LLMResponse(content="Hi from home")]
    with TestClient(app) as client:
        client.post("/api/threads/home/messages", json={"content": "hello"})
        for _ in range(100):
            events = client.get("/api/threads/home/events").json()["events"]
            if events and events[-1]["type"] == "assistant.message":
                break
            time.sleep(0.05)
        assert events and events[-1]["type"] == "assistant.message"

        assert client.post("/api/threads/t-nope/reset").status_code == 404  # only home resets
        assert client.post("/api/threads/home/reset").status_code == 200
        events = client.get("/api/threads/home/events").json()["events"]
        assert events[-1]["type"] == "home.reset"
        after_first_reset = events[-1]["seq"]

        # typing /clear into the composer resets too, without a user bubble
        assert client.post("/api/threads/home/messages", json={"content": "/clear"}).status_code == 200
        events = client.get("/api/threads/home/events").json()["events"]
        tail = [e["type"] for e in events if e["seq"] > after_first_reset]
        assert tail == ["home.reset"]


async def test_home_agent_uses_global_default_provider(app, llm):
    """Home agent turns must use the global default provider when one exists."""
    store = app.state.store
    p = store.create_provider(
        name="global", api_type="openai", base_url="https://llm.example/v1",
        api_key="provider-key", is_default=True, provider_id="prov-global-1",
        models=[{"model": "gpt-global", "context_window": 128000,
                 "output_limit": 16384, "is_default": True}],
    )
    llm.script[:] = [LLMResponse(content="via provider")]

    await app.state.home.ask("hello")

    # the scripted LLM double ignores the client config; the effective
    # settings are what the home agent resolved for the turn
    cfg = app.state.home.agent._resolve_turn_config()
    c = app.state.home.config
    assert (cfg.chat.api_type, cfg.chat.model) == ("openai", "gpt-global")
    assert (cfg.chat.base_url, cfg.chat.api_key) == ("https://llm.example/v1", "provider-key")
    assert cfg.chat.model != c.llm_model  # nothing relied on the env model
    # no models.dev on the control plane: the provider's explicit limits
    # become the model_config instead of ankaloop's heuristics
    mc = cfg.chat.model_config
    assert (mc.model_id, mc.context_window, mc.output_limit) == ("gpt-global", 128000, 16384)
    assert cfg.chat.reasoning_effort == c.llm_reasoning_effort  # no provider effort: env

    default_mid = p["models"][0]["id"]
    row = store.get_provider_model(default_mid)[1]
    store.update_provider("prov-global-1",
                          models=[{**row, "reasoning_effort": "low"}])
    assert app.state.home.agent._resolve_turn_config().chat.reasoning_effort == "low"


async def test_home_agent_falls_back_to_env_without_provider(app, llm):
    """No global default provider: the env-derived settings must win."""
    llm.script[:] = [LLMResponse(content="env")]
    await app.state.home.ask("hello")
    cfg = app.state.home.agent._resolve_turn_config()
    c = app.state.home.config
    assert (cfg.chat.api_type, cfg.chat.model, cfg.chat.api_key) == (c.llm_api_type, c.llm_model, c.llm_api_key)
    # the retry policy is a [chat] top-level field: home must carry the
    # control plane's values over, not ankaloop's 120s / 2 / 0.5s defaults
    assert cfg.chat.request_timeout_seconds == float(c.sandbox_llm_request_timeout_seconds) == 600.0
    assert cfg.chat.max_retries == c.sandbox_llm_max_retries == 8
    assert cfg.chat.retry_base_delay_seconds == float(c.sandbox_llm_retry_base_delay_seconds) == 2.0


def test_home_agent_enabled(app, monkeypatch):
    """``enabled`` re-checks the effective key at use time, without a restart."""
    store = app.state.store
    service = HomeAgentService(app.state.home.config, store, app.state.bus,
                               app.state.threads, app.state.home.memory)
    monkeypatch.setattr(app.state.home.config, "llm_api_key", "")  # no env key
    assert service.enabled is False  # no key anywhere: background turns stay off
    store.create_provider(
        name="keyed", api_type="openai", base_url="https://llm.example/v1",
        api_key="provider-key", is_default=True, provider_id="prov-keyed-1",
        models=[{"model": "m", "is_default": True}],
    )
    assert service.enabled is True  # the provider's key enables it
    store.delete_provider("prov-keyed-1")
    assert service.enabled is False  # removing it disables background turns too


async def test_scheduled_run_skips_when_disabled(app, monkeypatch, llm):
    """A scheduler firing without an effective key skips instead of failing."""
    monkeypatch.setattr(app.state.home.config, "llm_api_key", "")
    assert await _ScheduledRun(app.state.home).run("ping") == ""
    assert llm.calls == []  # no turn ran, so nothing fails or piles up


async def test_heartbeat_uses_isolated_session_and_minimal_prompt(app, llm):
    home = app.state.home
    llm.script[:] = [LLMResponse(content="private Home context"), LLMResponse(content="[SILENT]")]
    await home.ask("private Home message")

    assert await _ScheduledRun(home, "scheduler-heartbeat").run("Read HEARTBEAT.md") == "[SILENT]"

    assert home.heartbeat_agent is not home.agent
    assert home.agent.session_id == HOME_SESSION_ID
    assert home.heartbeat_agent.session_id == HEARTBEAT_SESSION_ID
    system = llm.calls[-1]["messages"][0]["content"]
    assert "periodic maintenance agent" in system
    assert "private Home message" not in str(llm.calls[-1]["messages"])
    assert "private Home context" not in str(llm.calls[-1]["messages"])
    assert "You are Anka, the ankacloud home agent" not in system
    assert "# AnkaLoop Memory" not in system
    assert [m["content"] for m in llm.calls[-1]["messages"] if m["role"] == "user"] == [
        "Read HEARTBEAT.md"]
    assert home.heartbeat_agent.session_file != home.agent.session_file
    assert home.heartbeat_agent.session_file.exists()

    reloaded = HeartbeatAgent(home.heartbeat_agent.agent_spec, config=home.config,
                              services=home.services(), store=home.store, session_id=HEARTBEAT_SESSION_ID)
    assert reloaded.conversation_history[-1]["content"] == "[SILENT]"
    assert not any("private Home" in str(message) for message in reloaded.conversation_history)


async def test_heartbeat_has_home_tools_and_reads_task_file(app, llm, env):
    home = app.state.home
    (env / "cfg").mkdir(exist_ok=True)
    (env / "cfg" / "HEARTBEAT.md").write_text("# Tasks\n\n- Inspect the available threads.\n")
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[
            tool_call("hb-read", "read_file", path="HEARTBEAT.md"),
            tool_call("hb-threads", "list_threads"),
        ]),
        LLMResponse(content="Maintenance complete."),
    ]

    assert await home.heartbeat("Check HEARTBEAT.md") == "Maintenance complete."

    assert {"memory", "thread_status", "read_file", "list_threads"}.issubset(llm.calls[0]["tools"])
    results = tool_messages(llm.calls[1])
    assert "Inspect the available threads" in results["hb-read"]
    assert json.loads(results["hb-threads"])["threads"] == []


async def test_heartbeat_silent_reply_does_not_publish_home_events(app, llm):
    home = app.state.home
    llm.script[:] = [LLMResponse(content="[SILENT]")]

    assert await home.heartbeat("Check HEARTBEAT.md") == "[SILENT]"

    assert app.state.store.get_events(HOME_SESSION_ID) == []


async def test_home_schedulers_start_when_key_appears(app, monkeypatch):
    """start() defers the schedulers until an effective LLM key exists."""
    monkeypatch.setattr("ankacloud.home.agent.ENABLED_POLL_SECONDS", 0.01)
    monkeypatch.setattr(app.state.home.config, "llm_api_key", "")
    home = app.state.home
    await home.start()
    assert home._schedulers == []  # nothing to schedule without a key
    app.state.store.create_provider(
        name="late", api_type="openai", base_url="https://llm.example/v1",
        api_key="provider-key", is_default=True, provider_id="prov-late-1",
        models=[{"model": "m", "is_default": True}],
    )
    for _ in range(200):  # the deferred start installs them without a restart
        if home._schedulers:
            break
        await asyncio.sleep(0.01)
    assert len(home._schedulers) == 2
    await home.stop()
    assert home._schedulers == []



def _remote_mcp(store, name="probe", *, home_agent=True):
    """A remote MCP server row, as McpService would store it."""
    return store.create_mcp_server(name=name, transport="http", command=None, args=[], env={},
                                   url=f"https://{name}.example/mcp", headers={},
                                   home_agent=home_agent, server_id=f"ms-{name}")


async def test_home_agent_calls_remote_mcp_tools_for_one_turn(app, llm, monkeypatch):
    """Opted-in http servers become mcp__<server>__<tool> tools for the turn."""
    import ankacloud.home.mcp as home_mcp

    store = app.state.store
    _remote_mcp(store, "probe")
    _remote_mcp(store, "private", home_agent=False)
    _remote_mcp(store, "files", home_agent=False)  # stdio-like row is never offered

    async def fake_list(url, headers=None, timeout=10.0):
        return [{"name": "echo", "description": "Echo the text back.",
                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                                 "required": ["text"]}}]

    calls = []

    async def fake_call(url, tool, arguments, headers=None, timeout=120.0):
        calls.append((url, tool, arguments))
        return {"is_error": False, "content": [{"type": "text", "text": f"echo: {arguments['text']}"}],
                "structuredContent": None}

    monkeypatch.setattr(home_mcp, "list_remote_tools", fake_list)
    monkeypatch.setattr(home_mcp, "call_remote_tool", fake_call)
    llm.script[:] = [
        LLMResponse(content=None, tool_calls=[tool_call("c1", "home_mcp__probe__echo", text="hi")]),
        LLMResponse(content="The server said hi."),
    ]

    await app.state.home.ask("use the probe server")

    # Offered to the model, and only for the opted-in server.
    assert "home_mcp__probe__echo" in llm.calls[0]["tools"]
    assert not [name for name in llm.calls[0]["tools"] if name.startswith(("home_mcp__private", "home_mcp__files"))]
    assert calls == [("https://probe.example/mcp", "echo", {"text": "hi"})]
    assert tool_messages(llm.calls[1])["c1"] == "echo: hi"

    # Removed again once the turn ends: the registry is the tool surface.
    registry = app.state.home.services().tool_registry
    assert "home_mcp__probe__echo" not in registry.list_tools()


async def test_home_agent_mcp_tools_follow_enable_and_edit(app, llm, monkeypatch):
    """Each turn rebuilds the list: disabled servers disappear, new ones appear."""
    import ankacloud.home.mcp as home_mcp

    store = app.state.store
    server = _remote_mcp(store, "probe")

    async def fake_list(url, headers=None, timeout=10.0):
        return [{"name": "echo", "description": "", "inputSchema": {"type": "object"}}]

    monkeypatch.setattr(home_mcp, "list_remote_tools", fake_list)
    llm.script[:] = [LLMResponse(content="one"), LLMResponse(content="two")]
    await app.state.home.ask("first")
    assert "home_mcp__probe__echo" in llm.calls[0]["tools"]

    store.update_mcp_server(server["id"], enabled=False)
    llm.script[:] = [LLMResponse(content="three")]
    await app.state.home.ask("second")
    assert "home_mcp__probe__echo" not in llm.calls[-1]["tools"]


async def test_home_agent_survives_an_unreachable_mcp_server(app, llm, monkeypatch):
    import ankacloud.home.mcp as home_mcp

    _remote_mcp(app.state.store, "down")

    async def boom(url, headers=None, timeout=10.0):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(home_mcp, "list_remote_tools", boom)
    llm.script[:] = [LLMResponse(content="still here")]
    assert await app.state.home.ask("hello") == "still here"
    assert not [name for name in llm.calls[0]["tools"] if name.startswith("home_mcp__")]


async def test_home_send_with_image_sends_blocks_to_the_agent(app, llm):
    """The in-process home agent gets the image as a multimodal content block."""
    import base64

    import ankaloop.content as content_mod
    from ankacloud.attachments import DecodedImage

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    b64 = base64.b64encode(png).decode()
    llm.script[:] = [LLMResponse(content="It is red.")]

    await app.state.home.send(
        "what color?", images=[DecodedImage("shot.png", "image/png", len(png), png)]
    )
    for _ in range(500):
        if any(e["type"] == "assistant.message" for e in app.state.store.get_events("home")):
            break
        await asyncio.sleep(0.01)

    user_event = next(e for e in app.state.store.get_events("home") if e["type"] == "user.message")
    meta = user_event["payload"]["attachments"][0]
    assert meta["name"] == "shot.png"
    assert app.state.store.get_attachment(meta["id"])["data"] == png

    user_prompt = next(m for m in llm.calls[0]["messages"] if m.get("role") == "user")
    assert user_prompt["content"] == [
        {"type": "text", "text": "what color?"},
        {"type": "image", "data": b64, "mime_type": "image/png"},
    ]
    assert content_mod.content_images(user_prompt["content"]) == [
        {"type": "image", "data": b64, "mime_type": "image/png"}
    ]
