import asyncio
import json
import sys
from pathlib import Path

import pytest

from agent_bridge import acp_client
from agent_bridge.activity import ActivityLog
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.config import ConfigError, load_registry
from agent_bridge.registry import AgentRegistry
from agent_bridge.server import build_server

# Real stdio traffic through the SDK without a CLI login or model calls.
AGENT = """
import json, sys
from pathlib import Path

def send(**data):
    print(json.dumps(dict(jsonrpc="2.0", **data)), flush=True)

def update(kind, **data):
    send(method="session/update", params=dict(sessionId="session", update=dict(sessionUpdate=kind, **data)))

def reply(text):
    update("agent_message_chunk", content=dict(type="text", text=text))

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    params = request["params"]
    with open("methods", "a") as out:
        print(method, file=out)
    if method == "initialize":
        assert params["clientCapabilities"]["session"]["tokenUsage"] == {}
        result = dict(protocolVersion=1, agentCapabilities=dict(loadSession=True))
    elif method == "session/new":
        assert params["cwd"] == str(Path.cwd())
        result = dict(sessionId="session")
    elif method == "session/cancel":
        continue
    elif method == "session/prompt":
        message = params["prompt"][0]["text"]
        update("agent_thought_chunk", content=dict(type="text", text="secret"))
        update("plan", entries=[dict(content="Check", status="pending", priority="high")])
        update("tool_call", toolCallId="tool", title="Reading", rawOutput="secret")
        update("usage_update", used=1234, size=5000, cumulativeUsage=dict(totalTokens=9999))
        if message == "wait":
            continue
        if message == "fail":
            send(id=request["id"], error=dict(code=-32603, message="secret"))
            continue
        if message == "permission" or message.startswith("permission\\n\\nWorkflow step 1 "):
            options = [dict(optionId=k, name=k, kind=k) for k in ("allow_always","allow_once","reject_once")]
            send(id=99, method="session/request_permission", params=dict(sessionId="session",
                 toolCall=dict(toolCallId="tool", title="Read docs"), options=options))
            decision = json.loads(sys.stdin.readline())["result"]["outcome"]
            reply(decision["optionId"])
        else:
            reply("Hello ")
            reply(message)
        if message == "world":
            for n in (1, 2):
                update("token_usage", usage=dict(inputTokens=n, outputTokens=1, totalTokens=n+1))
        result = dict(stopReason="end_turn")
    send(id=request["id"], result=result)
"""


@pytest.fixture
async def bridge(tmp_path, monkeypatch, request):
    pytest.importorskip("acp")
    monkeypatch.setenv("AGENT_BRIDGE_ACP_CONTROLS", getattr(request, "param", "0"))
    path = tmp_path / "agents.json"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    path.write_text(json.dumps({"agents": {
        "local": {"url": "acp://copilot", "cwd": str(tmp_path), "capabilities": ["plan"]},
        "off": {"url": "acp://agy", "cwd": str(tmp_path), "enabled": False},
    }}))
    monkeypatch.setitem(acp_client.COMMANDS, "acp://copilot", (sys.executable, "-u", "-c", AGENT))
    activity = ActivityLog(store=SQLiteActivityStore(tmp_path / "activity.db"))
    registry = AgentRegistry(load_registry(path))
    server = build_server(registry, activity)

    async def call(tool="send_message", **args):
        if tool in {"send_message", "get_task", "cancel_task"}:
            args.setdefault("agent", "local")
        result = await server.call_tool("a2a_" + tool, args)
        return result.structured_content or json.loads(result.content[0].text)

    async with server._lowlevel_server.lifespan(server._lowlevel_server):
        yield call, activity, registry


async def test_trusted_local_discovery_and_opt_in(bridge, tmp_path, monkeypatch):
    call, _, registry = bridge
    local, off = (await call("list_agents"))["agents"]
    assert local["reachable"] and local["streaming"] and local["protocol"] == "acp"
    assert not off["enabled"] and off["protocol"] == "acp"
    assert registry.http_aliases() == {}
    with pytest.raises(ValueError, match="trusted registry"):
        await registry.add("other", "acp://agy", None, True)
    with pytest.raises(Exception, match="disabled"):
        await call(agent="off", message="hi")
    monkeypatch.setattr(acp_client, "find_spec", lambda name: None)
    assert "[acp]" in (await call("list_agents", refresh=True))["agents"][0]["error"]
    assert not (tmp_path / "methods").exists()


def test_reject_implicit_project_acp_and_relative_cwd(tmp_path, monkeypatch):
    path = tmp_path / ".agent-bridge.json"
    path.write_text(json.dumps({"agents": {"agent": {"url": "acp://agy", "cwd": "."}}}))
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="trusted"):
        load_registry(path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    with pytest.raises(ConfigError, match="absolute"):
        load_registry(path)


@pytest.mark.parametrize("key,value", [("description", 42), ("description", " "), ("instructions_file", "role.md")])
def test_invalid_acp_role_config(tmp_path, monkeypatch, key, value):
    path = tmp_path / "agents.json"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    spec = {"url": "acp://agy", "cwd": str(tmp_path), key: value}
    path.write_text(json.dumps({"agents": {"local": spec}}))
    with pytest.raises(ConfigError, match=key):
        load_registry(path)


async def test_acp_role_card_and_first_prompt(bridge, tmp_path):
    call, _, registry = bridge
    role = tmp_path / "reviewer.md"
    role.write_text("Review changes only.\n")
    data = json.loads(registry.config_path.read_text())
    data["agents"]["local"].update(
        description="Local reviewer", capabilities=["review", "tests"], instructions_file=str(role)
    )
    registry.config_path.write_text(json.dumps(data))
    registry.refresh_from_disk()
    local = (await call("list_agents"))["agents"][0]
    assert local["description"] == "Local reviewer"
    assert [s["name"] for s in local["skills"]] == ["review", "tests"]
    assert local["instructions"]["text"] == role.read_text()
    assert not (tmp_path / "methods").exists()

    first = await call("route_message", capability="review", message="Check the diff")
    assert first["text"] == "Hello Role instructions:\nReview changes only.\n\nTask:\nCheck the diff"
    role.write_text("Review tests only.")
    follow = await call(message="again", context_id=first["context_id"])
    assert follow["text"] == "Hello again"
    assert "Review tests only." in (await call(message="Check tests"))["text"]


async def test_invalid_acp_role_does_not_start_agent(bridge, tmp_path):
    call, _, registry = bridge
    role = tmp_path / "missing.md"
    data = json.loads(registry.config_path.read_text())
    data["agents"]["local"]["instructions_file"] = str(role)
    registry.config_path.write_text(json.dumps(data))
    for content in (None, b"  ", b"\xff", b"x" * 20_001):
        if content is not None:
            role.write_bytes(content)
        with pytest.raises(Exception, match="instructions_file"):
            await call(message="Check tests")
    assert not (tmp_path / "methods").exists()


async def test_stream_usage_and_follow_up(bridge, monkeypatch, tmp_path):
    call, activity, _ = bridge
    previews = []
    record = activity.record

    async def capture(**kwargs):
        previews.append(kwargs["text"])
        return await record(**kwargs)

    monkeypatch.setattr(activity, "record", capture)
    first = await call(message="world")
    assert first["state"] == "completed" and first["text"] == "Hello world"
    assert (await activity.list())[0].usage == {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
    assert "pending: Check" in previews and "Reading (pending)" in previews
    assert "secret" not in str(previews)
    follow = await call(message="again", context_id=first["context_id"])
    assert (tmp_path / "methods").read_text().count("session/new") == 1
    assert follow["text"] == "Hello again" and follow["task_id"] != first["task_id"]
    assert (await activity.list())[0].usage is None
    assert await call("get_task", task_id=first["task_id"]) == first
    with pytest.raises(Exception, match="Unknown or busy"):
        await call(message="hi", context_id="untrusted")


@pytest.mark.parametrize("decision", ["allow_once", "reject_once"])
async def test_permission_requires_explicit_answer(bridge, decision):
    call, _, _ = bridge
    result = await call(message="permission")
    assert result["state"] == "input_required" and "Read docs" in result["text"]
    key = result["task_id"]
    with pytest.raises(Exception, match="allow_once"):
        await call(task_id=key, message="allow_always")
    assert await call("get_task", task_id=key) == result
    final = await call(task_id=key, message=decision)
    assert final["state"] == "completed" and final["text"] == decision


async def test_background_poll_cancel_and_failure(bridge, tmp_path):
    call, activity, _ = bridge
    result = await call(message="wait", timeout_s=0)
    assert not result["done"]
    key = result["task_id"]
    async with asyncio.timeout(5):
        while (await call("get_task", task_id=key))["text"] != "Reading (pending)":
            await asyncio.sleep(0.01)
    assert (await call("cancel_task", task_id=key))["state"] == "canceled"
    assert (await activity.list())[0].state == "canceled"
    assert "session/cancel" in (tmp_path / "methods").read_text()
    error = await call(message="fail")
    assert error["state"] == "failed" and "secret" not in error["text"]


async def test_cancel_permission_and_busy_session(bridge):
    call, activity, _ = bridge
    paused = await call(message="permission")
    with pytest.raises(Exception, match="busy"):
        await call(message="again", context_id=paused["context_id"])
    async with asyncio.timeout(5):
        final = await call("cancel_task", task_id=paused["task_id"])
    assert final["state"] == "canceled"
    assert (await activity.list())[0].state == "canceled"


async def test_idle_session_expires_but_background_result_remains(bridge, monkeypatch):
    call, activity, _ = bridge
    monkeypatch.setattr(acp_client, "IDLE_SECONDS", 0.02)
    result = await call(message="world", timeout_s=0)
    async with asyncio.timeout(5):
        while (await activity.list())[0].state == "working":
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert (await call("get_task", task_id=result["task_id"]))["text"] == "Hello world"
    with pytest.raises(Exception, match="Unknown"):
        await call(message="again", context_id=result["context_id"])


async def test_session_limit_keeps_active_turns_and_evicts_idle_ones(bridge, monkeypatch):
    call, _, _ = bridge
    monkeypatch.setattr(acp_client, "MAX_SESSIONS", 1)
    first = await call("route_message", capability="plan", message="permission")
    with pytest.raises(Exception, match="No available"):
        await call("route_message", capability="plan", message="new")
    with pytest.raises(Exception, match="Too many active"):
        await call(message="new")
    await call(message="reject_once", task_id=first["task_id"])
    second = await call(message="new")
    assert second["state"] == "completed" and second["context_id"] != first["context_id"]
    with pytest.raises(Exception, match="Unknown"):
        await call(message="follow up", context_id=first["context_id"])


@pytest.mark.parametrize("bridge", ["1"], indirect=True)
async def test_dashboard_is_sole_authority_for_each_request(bridge, tmp_path):
    call, _, _ = bridge
    dashboard = SQLiteActivityStore(tmp_path / "activity.db")

    async def wait_for_state(state):
        async with asyncio.timeout(5):
            while True:
                rows = dashboard.controls()
                if not rows and state is None:
                    return
                if rows and rows[0]["state"] == state and not rows[0]["pending"]:
                    return rows[0]
                await asyncio.sleep(0.02)

    context = None
    for answer in ("allow_once", "reject_once"):
        result = await call(message="permission", context_id=context)
        context = result["context_id"]
        assert "authenticated dashboard" in result["text"]
        with pytest.raises(Exception, match="dashboard"):
            await call(message="allow_once", task_id=result["task_id"])
        row = await wait_for_state("input_required")
        assert row["title"] == "Read docs" and row["task_id"] == result["task_id"]
        assert dashboard.decide(row["request_id"], answer)
        assert not dashboard.decide(row["request_id"], "allow_once")
        idle = await wait_for_state("idle")
        assert not dashboard.decide(row["request_id"], "allow_once")
        assert (await call("get_task", task_id=row["task_id"]))["text"] == answer
        timeline = dashboard.get(row["task_id"])["details"]["timeline"]
        assert any(step["event"] == "permission" and answer in step["text"] for step in timeline)
    assert dashboard.decide(idle["request_id"], "close")
    await wait_for_state(None)
    assert (await call("manage_sessions"))["sessions"] == []


async def test_manage_sessions_and_workflow_permission(bridge):
    call, _, _ = bridge
    with pytest.raises(Exception, match="disabled"):
        await call("run_workflow", agents=["local", "off"], message="hello")
    assert (await call("manage_sessions"))["sessions"] == []
    paused = await call("run_workflow", agents=["local", "local"], message="permission")
    assert paused["state"] == "input_required" and paused["steps"] == []
    resume = {"workflow_id": paused["workflow_id"]}
    assert await call("run_workflow", **resume) == paused
    await call(message="reject_once", task_id=paused["task_id"])
    done = await call("run_workflow", **resume)
    assert len(done["steps"]) == 2 and "reject_once" in done["text"]
    with pytest.raises(Exception, match="paused"):
        await call("run_workflow", **resume)
    sessions = (await call("manage_sessions"))["sessions"]
    assert len(sessions) == 2 and all(s["state"] == "idle" for s in sessions)
    remaining = await call("manage_sessions", close_context_id=done["context_id"])
    assert len(remaining["sessions"]) == 1


@pytest.mark.parametrize("adapter, command", [("codex", "codex-acp"), ("claude", "claude-agent-acp")])
def test_adapter_executable(adapter, command, monkeypatch, tmp_path):
    from agent_bridge.config import AgentEntry

    monkeypatch.setattr(acp_client, "find_spec", lambda name: True)
    monkeypatch.setattr(acp_client.shutil, "which", lambda name: str(tmp_path / name))
    entry = AgentEntry("local", f"acp://{adapter}", cwd=str(tmp_path))
    assert acp_client._command(entry) == (str(tmp_path / command),)


@pytest.mark.parametrize("command", [None, [], "python", ["python"], ["/bin/sh", 3], ["/bin/sh", "\0"]])
def test_custom_command_validation(tmp_path, monkeypatch, command):
    path = tmp_path / "agents.json"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    spec = {"url": "acp://custom", "cwd": str(tmp_path), "command": command}
    path.write_text(json.dumps({"agents": {"test": spec}}))
    with pytest.raises(ConfigError, match="command"):
        load_registry(path)


def test_custom_command_only_in_trusted_custom_entries(tmp_path, monkeypatch):
    path = tmp_path / ".agent-bridge.json"
    spec = {"url": "acp://custom", "cwd": str(tmp_path), "command": [sys.executable]}
    path.write_text(json.dumps({"agents": {"test": spec}}))
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="trusted"):
        load_registry(path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    for url in ("acp://copilot", "http://localhost"):
        spec["url"] = url
        path.write_text(json.dumps({"agents": {"test": spec}}))
        with pytest.raises(ConfigError, match="acp://custom"):
            load_registry(path)


async def test_custom_examples_over_stdio(bridge, tmp_path):
    call, activity, registry = bridge
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / "examples/acp/agents.example.json").read_text())
    for spec in data["agents"].values():
        spec["cwd"] = str(root)
        if "command" in spec:
            spec["command"][0] = sys.executable
    data["agents"]["missing"] = {
        "url": "acp://custom", "cwd": str(tmp_path),
        "command": [str(tmp_path / "missing-cli"), "private-arg"],
    }
    registry.config_path.write_text(json.dumps(data))
    registry.refresh_from_disk()
    agents = (await call("list_agents"))["agents"]
    assert {a["name"] for a in agents if a["reachable"]} == {"echo", "coding"}
    assert "private-arg" not in str(agents) and "missing-cli" not in str(agents)
    with pytest.raises(ValueError, match="trusted"):
        await registry.add("echo", "http://localhost", None, True)
    echo = await call(agent="echo", message="Hello ACP!")
    assert echo["text"] == "Hello ACP!" and echo["state"] == "completed"
    for decision in ("reject_once", "allow_once"):
        request = await call(agent="coding", message="List definitions")
        assert request["state"] == "input_required" and "config.py" in request["text"]
        result = await call(agent="coding", task_id=request["task_id"], message=decision)
        assert result["state"] == "completed"
        assert result["text"].startswith("config.py — ")
        assert ("load_registry" in result["text"]) == (decision == "allow_once")
        events = {step["event"] for step in (await activity.list())[0].details["timeline"]}
        assert {"plan", "tool_call", "input_required", "tool_call_update", "agent_message_chunk"} <= events


def test_format_stderr_tail_redacts_and_truncates():
    raw = b"auth failed\nAuthorization: Bearer supersecretvalue123456\n" + b"x" * 300
    formatted = acp_client.format_stderr_tail(raw)
    assert "supersecretvalue123456" not in formatted
    assert len(formatted) <= acp_client.MAX_STDERR_PREVIEW_CHARS


async def test_session_metadata_persists_without_controls(bridge):
    call, activity, _ = bridge
    result = await call(message="world")
    assert result["state"] == "completed"
    # Give the background monitor task one beat to flush metadata if needed.
    await asyncio.sleep(0.1)
    sessions = activity.store.list_sessions()
    assert any(s["context_id"] == result["context_id"] for s in sessions)
