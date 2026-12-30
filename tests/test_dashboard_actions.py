import json
import sys

import pytest
from a2a.types import AgentCard
from fastapi.testclient import TestClient

from mcp_a2a_bridge import acp_client, client
from mcp_a2a_bridge.activity import ActivityLog
from mcp_a2a_bridge.config import load_registry
from mcp_a2a_bridge.dashboard import build_dashboard_app
from mcp_a2a_bridge.registry import AgentRegistry
from tests.test_acp import AGENT

EDIT = "/api/manage/agent"
PROMPT = "/api/manage/prompt"
HEADERS = {"Authorization": "Bearer test", "X-Agent-Bridge": "1"}
REMOTE = {"name": "echo", "url": "https://example.org"}


@pytest.fixture
def path(tmp_path, monkeypatch):
    path = tmp_path / "agents.json"
    monkeypatch.setenv("A2A_BRIDGE_CONFIG", str(path))
    return path


@pytest.fixture
def api(path):
    async def fetch(entry):
        return AgentCard(name=entry.name, description="Test", version="1")

    registry = AgentRegistry(load_registry(path), fetch_card=fetch)
    with TestClient(build_dashboard_app(registry, ActivityLog(), bearer_token="test"), headers=HEADERS) as http:
        yield http


def test_management_requires_signed_in_same_origin(path, api):
    public = TestClient(build_dashboard_app(AgentRegistry(load_registry(path)), ActivityLog()))
    assert public.get(EDIT, headers=HEADERS).status_code == 403
    assert public.post(PROMPT, json={"agent": "echo", "message": "hi"}, headers=HEADERS).status_code == 403
    assert api.get(EDIT, headers={"Authorization": ""}).status_code == 401
    assert api.post(EDIT, json={"agent": REMOTE}, headers={"X-Agent-Bridge": ""}).status_code == 403
    assert api.post(EDIT, json={"agent": REMOTE}, headers={"Origin": "https://example.org"}).status_code == 403
    assert not path.exists()


@pytest.mark.parametrize("fields", [
    {"url": "https://user@example.org"}, {"url": "file:///tmp"}, {"url": "http://example.org:abc"},
    {"url": "acp://custom", "cwd": "/tmp"}, {"url": "acp://codex", "cwd": "."},
    {"command": ["example"]}, {"instructions_file": "/tmp/role"}, {"headers": {"x": "no"}},
    {"role_instructions": "local only"}, {"usd_per_million": {"input": -1, "output": 1}},
])
def test_unsupported_settings_leave_registry_untouched(api, path, fields):
    assert api.post(EDIT, json={"agent": REMOTE | fields}).status_code == 422
    assert not path.exists()


def test_edit_preserves_private_fields_and_requires_explicit_current_removal(api, path):
    spec = {"url": REMOTE["url"], "headers": {"X-Key": "hidden"}, "description": "metadata"}
    path.write_text(json.dumps({"agents": {"echo": spec}, "extra": 1}))
    response = api.get(EDIT + "?name=echo")
    assert "hidden" not in response.text
    data = response.json()
    assert data["has_headers"]
    version = {"original": "echo", "revision": data["revision"]}
    assert api.post(EDIT, json=version).status_code == 422
    assert api.post(EDIT, json=version | {"agent": dict(REMOTE, url="https://elsewhere.test")}).status_code == 409
    assert api.post("/api/agents/echo/enabled", json={"enabled": False}).is_success
    assert api.post(EDIT, json=version | {"agent": None}).status_code == 409
    version["revision"] = api.get(EDIT + "?name=echo").json()["revision"]
    assert api.post(EDIT, json=version | {"agent": dict(REMOTE, name="new")}).is_success
    assert json.loads(path.read_text()) == {"agents": {"new": spec | {"enabled": False}}, "extra": 1}
    assert path.stat().st_mode & 0o077 == 0
    assert api.post(PROMPT, json={"agent": "new", "message": "hi"}).status_code == 409
    current = api.get(EDIT + "?name=new").json()
    removed = api.post(EDIT, json={"original": "new", "revision": current["revision"], "agent": None})
    assert removed.json() == {"agents": []}


def test_acp_role_and_file_fallback(api, path, monkeypatch):
    pytest.importorskip("acp")
    monkeypatch.setenv("A2A_BRIDGE_DASHBOARD_TOKEN", "test")
    script = "import os\nassert not os.getenv('A2A_BRIDGE_DASHBOARD_TOKEN')\n" + AGENT
    monkeypatch.setitem(acp_client.COMMANDS, "acp://copilot", (sys.executable, "-u", "-c", script))
    role = path.with_name("role.md")
    role.write_text("Original")
    spec = {"url": "acp://copilot", "cwd": str(path.parent), "instructions_file": str(role)}
    path.write_text(json.dumps({"agents": {"local": spec}}))

    def set_role(text):
        edit = api.get(EDIT + "?name=local").json()
        assert edit["has_file"]
        agent = edit["agent"] | {"description": "Reviewer", "role_instructions": text, "capabilities": ["review"]}
        response = api.post(EDIT, json={"agent": agent, "original": "local", "revision": edit["revision"]})
        return response.json()["agents"][0]

    assert set_role("Cite lines")["instructions"]["text"] == "Cite lines"
    result = api.post(PROMPT, json={"agent": "local", "message": "check"}).json()
    assert result["text"] == "Hello Role instructions:\nCite lines\n\nTask:\ncheck"
    assert result["activity_id"] == result["task_id"]
    assert set_role("")["instructions"]["text"] == "Original"
    entry = load_registry(path).agents["local"]
    assert acp_client._first_prompt(entry, "hi").startswith("Role instructions:\nOriginal")
    assert role.read_text() == "Original"


def test_health_refresh_and_cache(path):
    calls = []

    async def fetch(entry):
        calls.append(entry.name)
        if len(calls) == 2:
            raise RuntimeError("offline")
        return AgentCard(name=entry.name, description="Test", version="1")

    path.write_text(json.dumps({"agents": {"echo": REMOTE, "disabled": dict(REMOTE, enabled=False)}}))
    registry = AgentRegistry(load_registry(path), fetch_card=fetch)
    with TestClient(build_dashboard_app(registry, ActivityLog()), headers=HEADERS) as http:
        agents = http.get("/api/agents").json()["agents"]
        assert agents[0]["health"]["latency_ms"] >= 0 and "health" not in agents[1]
        assert http.get("/api/agents").json()["agents"] == agents
        events = registry.subscribe()
        assert http.post("/api/agents/refresh").is_success
        assert "offline" in events.get_nowait()["agents"][0]["error"]
        assert http.get("/api/agents").json()["agents"][0]["reachable"]
        registry.unsubscribe(events)
        assert calls == ["echo"] * 3


def test_playground_tracks_usage_and_sanitizes_failures(api, monkeypatch):
    async def send(entry, card, message, on_update):
        if message == "fail":
            raise RuntimeError("private details")
        return client.A2AResult("completed", message, "remote", None, True, {"input_tokens": 100, "output_tokens": 50})

    monkeypatch.setattr(client, "send_message", send)
    data = {"agent": dict(REMOTE, usd_per_million={"input": 2, "output": 4})}
    assert api.post(EDIT, json=data).is_success
    assert api.post(EDIT, json=data).status_code == 409
    prompt = {"agent": "echo", "message": "hi"}
    result = api.post(PROMPT, json=prompt).json()
    assert result["text"] == "hi"
    task, = api.get("/api/tasks").json()["tasks"]
    assert task["id"] == result["activity_id"] and task["source"] == "Playground"
    assert task["usage"]["total_tokens"] == 150
    assert task["details"]["estimated_usd"] == pytest.approx(0.0004)
    error = api.post(PROMPT, json=dict(prompt, message="fail"))
    assert error.status_code == 502 and "private details" not in error.text
    assert "private details" not in api.get("/api/tasks").text


async def test_registry_list_keeps_temporary_agents_and_redacts_header_errors(path):
    async def fetch(entry):
        if entry.headers:
            raise ValueError(entry.headers["X-Key"])
        return AgentCard(name=entry.name, description="Test", version="1")

    path.write_text(json.dumps({"agents": {"echo": dict(REMOTE, headers={"X-Key": "hidden"})}}))
    registry = AgentRegistry(load_registry(path), fetch_card=fetch)
    await registry.add("temporary", "http://example.test", None, persist=False)
    protected, temporary = await registry.resolve_all()
    assert protected.error and "hidden" not in protected.error
    assert temporary.entry.name == "temporary"
