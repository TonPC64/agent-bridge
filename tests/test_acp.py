import asyncio
import json
import sys

import pytest

from mcp_a2a_bridge import acp_client
from mcp_a2a_bridge.activity import ActivityLog
from mcp_a2a_bridge.config import ConfigError, load_registry
from mcp_a2a_bridge.registry import AgentRegistry
from mcp_a2a_bridge.server import build_server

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
        if message == "permission":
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
async def bridge(tmp_path, monkeypatch):
    pytest.importorskip("acp")
    path = tmp_path / "agents.json"
    monkeypatch.setenv("A2A_BRIDGE_CONFIG", str(path))
    path.write_text(json.dumps({"agents": {
        "local": {"url": "acp://copilot", "cwd": str(tmp_path)},
        "off": {"url": "acp://agy", "cwd": str(tmp_path), "enabled": False},
    }}))
    monkeypatch.setitem(acp_client.COMMANDS, "acp://copilot", (sys.executable, "-u", "-c", AGENT))
    activity = ActivityLog()
    registry = AgentRegistry(load_registry(path))
    server = build_server(registry, activity)

    async def call(tool="send_message", **args):
        if tool != "list_agents":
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
    path = tmp_path / ".a2a-agents.json"
    path.write_text(json.dumps({"agents": {"agent": {"url": "acp://agy", "cwd": "."}}}))
    monkeypatch.delenv("A2A_BRIDGE_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="trusted"):
        load_registry(path)
    monkeypatch.setenv("A2A_BRIDGE_CONFIG", str(path))
    with pytest.raises(ConfigError, match="absolute"):
        load_registry(path)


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
    first = await call(message="permission")
    with pytest.raises(Exception, match="Too many active"):
        await call(message="new")
    await call(message="reject_once", task_id=first["task_id"])
    second = await call(message="new")
    assert second["state"] == "completed" and second["context_id"] != first["context_id"]
    with pytest.raises(Exception, match="Unknown"):
        await call(message="follow up", context_id=first["context_id"])
