import asyncio
import json

import pytest
from a2a.types import AgentCard

from agent_bridge import client as client_module
from agent_bridge import server as server_module
from agent_bridge.activity import ActivityLog
from agent_bridge.client import A2AResult
from agent_bridge.config import AgentEntry, Registry
from agent_bridge.registry import AgentRegistry
from agent_bridge.server import build_server
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.server import build_activity_log

EXPECTED_TOOLS = {
    "a2a_list_agents",
    "a2a_send_message",
    "a2a_get_task",
    "a2a_cancel_task",
    "a2a_add_agent",
    "a2a_manage_sessions",
    "a2a_route_message",
    "a2a_run_workflow",
    "a2a_wait_task",
    "a2a_broadcast",
    "a2a_get_artifact",
}


def payload(result):
    """Extract the structured dict from an MCP call_tool result."""
    if result.structured_content is not None:
        return result.structured_content
    # In mcp 2.0, results come as TextContent with JSON text
    if result.content and len(result.content) > 0:
        return json.loads(result.content[0].text)
    return result


def fake_registry(**agents):
    async def fetch(entry):
        return AgentCard(name=entry.name, description="d", version="1.0.0")

    return AgentRegistry(
        Registry(
            path=None,
            agents={n: AgentEntry(name=n, url=u, headers={}) for n, u in agents.items()},
        ),
        fetch_card=fetch,
    )


async def test_server_registers_expected_tools():
    server = build_server(fake_registry())
    tools = await server.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS


async def test_every_tool_has_a_description():
    server = build_server(fake_registry())
    for tool in await server.list_tools():
        assert tool.description, f"{tool.name} has no description"


async def test_list_agents_reports_reachability_instead_of_failing():
    async def fetch(entry):
        if entry.name == "bad":
            raise RuntimeError("refused")
        return AgentCard(name=entry.name, description="d", version="1.0.0")

    registry = AgentRegistry(
        Registry(
            path=None,
            agents={
                "good": AgentEntry(name="good", url="http://x", headers={}),
                "bad": AgentEntry(name="bad", url="http://y", headers={}),
            },
        ),
        fetch_card=fetch,
    )
    server = build_server(registry)

    agents = {a["name"]: a for a in payload(await server.call_tool("a2a_list_agents", {}))["agents"]}

    assert agents["good"]["reachable"] is True
    assert agents["bad"]["reachable"] is False
    assert "refused" in agents["bad"]["error"]


async def test_unknown_agent_is_a_tool_error():
    server = build_server(fake_registry(planner="http://x"))
    with pytest.raises(Exception) as exc:
        await server.call_tool("a2a_send_message", {"agent": "nope", "message": "hi"})
    assert "nope" in str(exc.value)


async def test_send_message_records_into_activity_log(monkeypatch):
    async def fake_send_message(
        entry, card, message, task_id=None, context_id=None, timeout_s=60, on_update=None
    ):
        return A2AResult(
            state="completed", text="done", task_id=task_id, context_id="ctx-1", done=True
        )

    monkeypatch.setattr(client_module, "send_message", fake_send_message)
    monkeypatch.setattr(server_module, "CLIENT_NAME", "claude")

    activity = ActivityLog()
    server = build_server(fake_registry(planner="http://x"), activity=activity)

    await server.call_tool("a2a_send_message", {"agent": "planner", "message": "hi"})

    entries = await activity.list()
    assert len(entries) == 1
    assert entries[0].id
    assert entries[0].agent == "planner"
    assert entries[0].source == "claude"
    assert entries[0].kind == "send_message"
    assert entries[0].state == "completed"
    assert entries[0].text == "done"


async def test_send_message_forwards_provider_selection(monkeypatch):
    received = []

    async def fake_send_message(entry, card, message, **kwargs):
        received.append(message)
        return A2AResult(state="completed", text="done", task_id=None, context_id="ctx-1", done=True)

    monkeypatch.setattr(client_module, "send_message", fake_send_message)
    await build_server(fake_registry(planner="http://x")).call_tool(
        "a2a_send_message", {"agent": "planner", "message": "inspect it", "provider": "litellm-auto"}
    )
    assert received == ["provider: litellm-auto\ninspect it"]


async def test_send_message_rejects_unknown_provider():
    with pytest.raises(Exception, match="provider must be one of"):
        await build_server(fake_registry(planner="http://x")).call_tool(
            "a2a_send_message", {"agent": "planner", "message": "inspect it", "provider": "ollama"}
        )


async def test_new_task_keeps_remote_task_id_unset_and_reconciles_activity(monkeypatch):
    """A synthetic dashboard id must never be sent to a server creating a task."""
    started = asyncio.Event()
    send_update = asyncio.Event()
    finish = asyncio.Event()
    sent_task_ids = []

    async def fake_send_message(entry, card, message, **kwargs):
        sent_task_ids.append(kwargs["task_id"])
        started.set()
        await send_update.wait()
        await kwargs["on_update"](
            A2AResult("working", "remote-task", "remote-task", "ctx-1", False)
        )
        await finish.wait()
        return A2AResult("completed", "done", "remote-task", "ctx-1", True)

    monkeypatch.setattr(client_module, "send_message", fake_send_message)
    activity = ActivityLog()
    server = build_server(fake_registry(planner="http://x"), activity=activity)

    call = asyncio.create_task(
        server.call_tool("a2a_send_message", {"agent": "planner", "message": "hi"})
    )
    await started.wait()

    entries = await activity.list()
    assert len(entries) == 1
    assert sent_task_ids == [None]
    synthetic_id = entries[0].id
    assert entries[0].state == "working"
    assert entries[0].text == "Dispatched to agent."

    send_update.set()
    finish.set()
    await call
    entries = await activity.list()
    assert len(entries) == 1
    assert entries[0].id == "remote-task"
    assert entries[0].id != synthetic_id
    assert entries[0].state == "completed"
    assert entries[0].text == "done"


async def test_send_message_records_a_transport_failure(monkeypatch):
    """Removing exception recording leaves dispatched tasks stuck as working."""
    async def fake_send_message(*args, **kwargs):
        raise RuntimeError("remote disconnected")

    monkeypatch.setattr(client_module, "send_message", fake_send_message)
    activity = ActivityLog()
    server = build_server(fake_registry(planner="http://x"), activity=activity)

    with pytest.raises(Exception, match="remote disconnected"):
        await server.call_tool("a2a_send_message", {"agent": "planner", "message": "hi"})

    entries = await activity.list()
    assert len(entries) == 1
    assert entries[0].state == "failed"
    assert entries[0].text == "remote disconnected"


async def test_get_task_records_into_activity_log(monkeypatch):
    async def fake_get_task(entry, card, task_id):
        return A2AResult(state="working", text="still going", task_id=task_id, context_id=None, done=False)

    monkeypatch.setattr(client_module, "get_task", fake_get_task)

    activity = ActivityLog()
    server = build_server(fake_registry(planner="http://x"), activity=activity)

    await server.call_tool("a2a_get_task", {"agent": "planner", "task_id": "task-2"})

    entries = await activity.list()
    assert entries[0].id == "task-2"
    assert entries[0].kind == "get_task"
    assert entries[0].state == "working"


async def test_cancel_task_records_into_activity_log(monkeypatch):
    async def fake_cancel_task(entry, card, task_id):
        return A2AResult(state="canceled", text="", task_id=task_id, context_id=None, done=True)

    monkeypatch.setattr(client_module, "cancel_task", fake_cancel_task)

    activity = ActivityLog()
    server = build_server(fake_registry(planner="http://x"), activity=activity)

    await server.call_tool("a2a_cancel_task", {"agent": "planner", "task_id": "task-3"})

    entries = await activity.list()
    assert entries[0].id == "task-3"
    assert entries[0].kind == "cancel_task"
    assert entries[0].state == "canceled"


def test_build_activity_log_uses_sqlite_store_when_enabled(monkeypatch, tmp_path):
    db_path = tmp_path / "activity.sqlite3"
    monkeypatch.setenv("AGENT_BRIDGE_DASHBOARD", "1")
    monkeypatch.setenv("AGENT_BRIDGE_ACTIVITY_DB", str(db_path))

    log = build_activity_log()

    assert isinstance(log._store, SQLiteActivityStore)
    assert db_path.parent.is_dir()  # SQLiteActivityStore creates parent dirs eagerly


def test_build_activity_log_is_in_memory_when_disabled(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_BRIDGE_DASHBOARD", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_ACTIVITY_DB", str(tmp_path / "should-not-be-created.sqlite3"))

    log = build_activity_log()

    assert log._store is None
    assert list(tmp_path.iterdir()) == []


def test_build_activity_log_degrades_to_in_memory_when_store_unwritable(monkeypatch, tmp_path, capsys):
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    readonly_dir.chmod(0o500)  # read+execute, no write -- blocks mkdir of a child dir
    unwritable_db_path = readonly_dir / "nested" / "activity.sqlite3"

    monkeypatch.setenv("AGENT_BRIDGE_DASHBOARD", "1")
    monkeypatch.setenv("AGENT_BRIDGE_ACTIVITY_DB", str(unwritable_db_path))

    try:
        log = build_activity_log()

        assert log._store is None

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() != ""
    finally:
        readonly_dir.chmod(0o700)


async def test_route_trusted_available_agent_by_rate_and_project(tmp_path, monkeypatch):
    from agent_bridge.config import ConfigError, load_registry, save_agent

    path = tmp_path / "agents.json"
    spec = {"capabilities": ["review"], "project": "app", "url": "http://example.test"}
    path.write_text(json.dumps({"agents": {
        "unknown": spec,
        "disabled": {**spec, "enabled": False, "usd_per_million": {"input": 0, "output": 0}},
        "other": {**spec, "project": "web", "usd_per_million": {"input": 0, "output": 0}},
        "offline": {**spec, "usd_per_million": {"input": 0, "output": 1}},
        "expensive": {**spec, "usd_per_million": {"input": 1, "output": 12}},
        "chosen": {**spec, "usd_per_million": {"input": 2, "output": 4}},
    }}))
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="trusted"):
        load_registry(path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(path))
    checked = []

    async def fetch(entry):
        checked.append(entry.name)
        if entry.name == "offline":
            raise RuntimeError()
        return AgentCard(name=entry.name)

    async def send(entry, card, message, **kwargs):
        assert entry.name == card.name == "chosen"
        return A2AResult("completed", "reviewed", "task", None, True, {"input_tokens": 100, "output_tokens": 50})

    monkeypatch.setattr(client_module, "send_message", send)
    registry = AgentRegistry(load_registry(path), fetch_card=fetch)
    store = SQLiteActivityStore(tmp_path / "activity.db")
    server = build_server(registry, ActivityLog(store=store))
    with pytest.raises(Exception, match="No available"):
        await server.call_tool("a2a_route_message", {"capability": "review", "message": "hi"})
    result = await server.call_tool("a2a_route_message", {"capability": "review", "message": "hi", "project": "app"})
    assert payload(result)["agent"] == "chosen" and checked == ["offline", "chosen"]
    details = store.get("task")["details"]
    assert details["estimated_usd"] == 0.0004 and details["project"] == "app"
    assert [item["event"] for item in details["timeline"]] == ["started", "completed"]
    with pytest.raises(ConfigError, match="trusted"):
        save_agent(path, AgentEntry("chosen", "http://example.invalid"))
    with pytest.raises(ValueError, match="trusted"):
        await registry.add("chosen", "http://example.invalid", None, False)


async def test_workflow_stops_on_failure_after_background_step(monkeypatch):
    sent = []

    async def send(entry, card, message, **kwargs):
        sent.append((entry.name, message))
        if entry.name == "plan":
            return A2AResult("working", "", "job", None, False)
        return A2AResult("failed", "error", "job2", None, True)

    async def poll(entry, card, task_id):
        return A2AResult("completed", "plan output", task_id, None, True)

    monkeypatch.setattr(client_module, "send_message", send)
    monkeypatch.setattr(client_module, "get_task", poll)
    server = build_server(fake_registry(plan="http://one", dev="http://two", review="http://three"))
    run = "a2a_run_workflow"
    first = payload(await server.call_tool(run, {"agents": ["plan", "dev", "review"], "message": "goal"}))
    final = payload(await server.call_tool(run, {"workflow_id": first["workflow_id"]}))
    assert final["agent"] == "dev" and final["state"] == "failed" and len(final["steps"]) == 2
    assert [agent for agent, _ in sent] == ["plan", "dev"]
    assert "goal" in sent[1][1] and "untrusted" in sent[1][1] and "plan output" in sent[1][1]


async def test_wait_task_polls_until_done(monkeypatch):
    states = iter([
        A2AResult("working", "step 1", "job-1", None, False),
        A2AResult("completed", "all done", "job-1", None, True),
    ])

    async def fake_get(entry, card, task_id):
        return next(states)

    monkeypatch.setattr(client_module, "get_task", fake_get)
    server = build_server(fake_registry(planner="http://one"))
    result = payload(
        await server.call_tool(
            "a2a_wait_task",
            {"agent": "planner", "task_id": "job-1", "timeout_s": 5, "poll_interval_s": 0.01},
        )
    )
    assert result["state"] == "completed"
    assert result["done"] is True
    assert result["text"] == "all done"


async def test_broadcast_runs_concurrently_and_isolates_failures(monkeypatch):
    activity = ActivityLog()

    async def fake_send(entry, card, message, **kwargs):
        if entry.name == "b":
            raise RuntimeError("agent b offline")
        return A2AResult("completed", f"reply from {entry.name}", f"task-{entry.name}", None, True)

    monkeypatch.setattr(client_module, "send_message", fake_send)
    server = build_server(fake_registry(a="http://one", b="http://two", c="http://three"), activity=activity)
    result = payload(
        await server.call_tool("a2a_broadcast", {"agents": ["a", "b", "c"], "message": "review diff"})
    )
    assert result["group_id"]
    by_agent = {item["agent"]: item for item in result["results"]}
    assert by_agent["a"]["state"] == "completed"
    assert by_agent["b"]["state"] == "failed"
    assert "agent b offline" in by_agent["b"]["error"]
    assert by_agent["c"]["state"] == "completed"

    recorded = {entry.id: entry for entry in await activity.list()}
    assert recorded["task-a"].details["group_id"] == result["group_id"]
    assert recorded["task-c"].details["group_id"] == result["group_id"]
