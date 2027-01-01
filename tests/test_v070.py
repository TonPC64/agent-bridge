import json

import pytest
from a2a.types import AgentCard

from agent_bridge import telemetry
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.artifacts import ArtifactStore
from agent_bridge.config import AgentEntry, Registry
from agent_bridge.http_transport import (
    BearerAuthASGIMiddleware,
    RateLimitASGIMiddleware,
    parse_tokens,
    validate_http_settings,
)
from agent_bridge.mcp_tasks import map_a2a_state_to_mcp
from agent_bridge.registry import AgentRegistry


def test_sqlite_workflow_and_acp_task_persistence(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.save_workflow("wf1", {"agents": ["a", "b"], "message": "go", "steps": [], "task_id": "t1"})
    assert store.list_workflows()[0]["workflow_id"] == "wf1"
    popped = store.pop_workflow("wf1")
    assert popped == {"agents": ["a", "b"], "message": "go", "steps": [], "task_id": "t1"}
    assert store.pop_workflow("wf1") is None

    store.save_acp_task(
        task_id="acp-1",
        agent="codex",
        state="completed",
        text="done",
        context_id="ctx-1",
        done=True,
        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    row = store.get_acp_task("codex", "acp-1")
    assert row is not None
    assert row["state"] == "completed"
    assert row["text"] == "done"
    assert row["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert store.get_acp_task("other", "acp-1") is None
    store.close()


def test_artifact_store_pagination_and_validation(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", max_files=2)
    saved = store.save_text("abcdefghij", name="big")
    p1 = store.read_page(saved["artifact_id"], offset=0, limit=4)
    assert p1["text"] == "abcd"
    assert p1["next_offset"] == 4
    p2 = store.read_page(saved["artifact_id"], offset=8, limit=4)
    assert p2["text"] == "ij"
    assert p2["next_offset"] is None

    with pytest.raises(ValueError):
        store.read_page("../etc/passwd")

    store.save_text("2", artifact_id="second")
    store.save_text("3", artifact_id="third")
    # LRU keeps only 2 files
    assert len(list((tmp_path / "artifacts").glob("*.json"))) == 2


def test_mcp_tasks_state_mapping():
    assert map_a2a_state_to_mcp("submitted")["status"] == "working"
    assert map_a2a_state_to_mcp("completed")["status"] == "completed"
    assert map_a2a_state_to_mcp("canceled")["status"] == "cancelled"
    assert map_a2a_state_to_mcp("input_required")["status"] == "input_required"
    auth = map_a2a_state_to_mcp("auth_required")
    assert auth["status"] == "failed"
    assert auth["auth_required"] is True


async def test_route_latency_and_spend_cap():
    fast_expensive = AgentEntry(
        name="fast",
        url="http://127.0.0.1:9001",
        capabilities=("review",),
        usd_per_million={"input": 5.0, "output": 15.0},
    )
    slow_cheap = AgentEntry(
        name="cheap",
        url="http://127.0.0.1:9002",
        capabilities=("review",),
        usd_per_million={"input": 0.5, "output": 1.0},
    )

    async def fetch(entry):
        return AgentCard(name=entry.name, description="d", version="1.0.0")

    reg = AgentRegistry(Registry(path=None, agents={"fast": fast_expensive, "cheap": slow_cheap}), fetch_card=fetch)
    reg._health["fast"] = {"latency_ms": 12.0}
    reg._health["cheap"] = {"latency_ms": 250.0}

    assert (await reg.route("review", None, acp_available=False, prefer="cost")).name == "cheap"
    assert (await reg.route("review", None, acp_available=False, prefer="latency")).name == "fast"
    assert (await reg.route("review", None, acp_available=False, prefer="latency", max_usd_per_million=5.0)).name == "cheap"
    with pytest.raises(ValueError, match="No available agent"):
        await reg.route("review", None, acp_available=False, max_usd_per_million=0.5)


async def test_http_multi_token_and_rate_limit():
    assert parse_tokens("alice:tok1, bob:tok2") == {"alice": "tok1", "bob": "tok2"}
    assert parse_tokens('{"ci": "tok3"}') == {"ci": "tok3"}
    validate_http_settings(host="0.0.0.0", bearer_token=None, named_tokens={"alice": "tok1"})

    seen = []

    async def ok_app(scope, receive, send):
        seen.append(scope.get("agent_bridge_client"))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerAuthASGIMiddleware(
        RateLimitASGIMiddleware(ok_app, requests_per_minute=1),
        named_tokens={"alice": "tok1"},
    )

    async def call(auth_header: bytes):
        events = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(msg):
            events.append(msg)

        scope = {
            "type": "http",
            "headers": [(b"authorization", auth_header)],
            "client": ("127.0.0.1", 1234),
        }
        await app(scope, receive, send)
        return events[0]["status"]

    assert await call(b"Bearer wrong") == 401
    assert await call(b"Bearer tok1") == 200
    assert await call(b"Bearer tok1") == 429
    assert seen == ["alice"]


def test_telemetry_noop_by_default(monkeypatch):
    monkeypatch.delenv("AGENT_BRIDGE_OTEL", raising=False)
    with telemetry.span("test.op", {"k": "v"}) as current:
        assert current is None
