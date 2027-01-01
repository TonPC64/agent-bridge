import json

import pytest
from a2a.types import AgentCard
from fastapi.testclient import TestClient

from agent_bridge.activity import ActivityLog
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.config import AgentEntry, ConfigError, Registry, parse_registry
from agent_bridge.dashboard import build_dashboard_app
from agent_bridge.registry import AgentRegistry, ResolvedAgent, resolved_agent_summary


def test_parse_registry_validates_acp_mcp_servers(monkeypatch, tmp_path):
    cfg = tmp_path / "agents.json"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(cfg))
    reg = parse_registry(
        cfg,
        {
            "agents": {
                "local": {
                    "url": "acp://codex",
                    "cwd": str(tmp_path),
                    "mcp_servers": [{"name": "docs", "command": "docs-mcp", "args": []}],
                }
            }
        },
    )
    assert reg.agents["local"].mcp_servers == ({"name": "docs", "command": "docs-mcp", "args": []},)

    with pytest.raises(ConfigError):
        parse_registry(
            cfg,
            {
                "agents": {
                    "remote": {
                        "url": "http://127.0.0.1:9000",
                        "mcp_servers": [{"name": "docs"}],
                    }
                }
            },
        )


def test_resolved_agent_summary_includes_usd_per_million():
    entry = AgentEntry(
        name="priced",
        url="http://127.0.0.1:9001",
        usd_per_million={"input": 1.5, "output": 6.0},
    )
    summary = resolved_agent_summary(ResolvedAgent(entry=entry, card=AgentCard(name="p", description="d", version="1"), error=None))
    assert summary["usd_per_million"] == {"input": 1.5, "output": 6.0}


def test_dashboard_workflows_endpoint_requires_token(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.save_workflow("wf-abc", {"agents": ["a", "b"], "message": "hi", "steps": [], "task_id": "t1"})
    reg = AgentRegistry(Registry(path=None, agents={}))

    unauth_app = build_dashboard_app(reg, ActivityLog(), dist_dir=tmp_path / "missing", bearer_token=None, store=store)
    with TestClient(unauth_app) as client:
        assert client.get("/api/workflows").json() == {"workflows": []}

    auth_app = build_dashboard_app(reg, ActivityLog(), dist_dir=tmp_path / "missing", bearer_token="secret", store=store)
    with TestClient(auth_app) as client:
        assert client.get("/api/workflows").status_code == 401
        resp = client.get("/api/workflows", headers={"Authorization": "Bearer secret"})
        assert resp.status_code == 200
        assert resp.json()["workflows"][0]["workflow_id"] == "wf-abc"
    store.close()
