from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.activity import ActivityLog
from agent_bridge.config import ConfigError, parse_registry
from agent_bridge.dashboard import build_dashboard_app
from agent_bridge.redaction import interpolate_env, redact_payload, redact_secrets, redaction_enabled
from agent_bridge.registry import AgentRegistry


def test_interpolate_env_replaces_placeholders():
    assert interpolate_env("Bearer ${MY_TOKEN}", {"MY_TOKEN": "tok-value"}) == "Bearer tok-value"
    assert interpolate_env("plain-value", {}) == "plain-value"


def test_interpolate_env_raises_key_error_without_secret():
    with pytest.raises(KeyError) as exc_info:
        interpolate_env("Bearer ${MISSING_VAR}", {})
    assert exc_info.value.args == ("MISSING_VAR",)


def test_parse_registry_interpolates_header_env(monkeypatch):
    monkeypatch.setenv("TEST_BRIDGE_TOKEN", "resolved-secret-value")
    registry = parse_registry(
        Path("/tmp/agents.json"),
        {"agents": {"demo": {"url": "http://127.0.0.1:9000", "headers": {"Authorization": "Bearer ${TEST_BRIDGE_TOKEN}"}}}},
    )
    assert registry.agents["demo"].headers["Authorization"] == "Bearer resolved-secret-value"


def test_parse_registry_rejects_unset_header_env(monkeypatch):
    monkeypatch.delenv("MISSING_BRIDGE_TOKEN", raising=False)
    with pytest.raises(ConfigError) as exc_info:
        parse_registry(
            Path("/tmp/agents.json"),
            {"agents": {"demo": {"url": "http://127.0.0.1:9000", "headers": {"Authorization": "Bearer ${MISSING_BRIDGE_TOKEN}"}}}},
        )
    assert "MISSING_BRIDGE_TOKEN" in str(exc_info.value)


def test_redact_secrets_masks_tokens_keys_and_emails():
    api_key = "sk-" + "a" * 24
    gh_token = "ghp_" + "b" * 24
    sample = f"Authorization: Bearer abcdef1234567890 key={api_key} gh={gh_token} user=alice@example.org"
    redacted = redact_secrets(sample)
    assert "abcdef1234567890" not in redacted
    assert api_key not in redacted
    assert gh_token not in redacted
    assert "alice@example.org" not in redacted
    assert "[REDACTED]" in redacted
    assert "[REDACTED_API_KEY]" in redacted
    assert "[REDACTED_TOKEN]" in redacted
    assert "[REDACTED_EMAIL]" in redacted


def test_redact_payload_masks_nested_text_without_touching_ids():
    api_key = "sk-" + "c" * 24
    payload = {
        "tasks": [
            {
                "id": "task-123",
                "agent": "planner",
                "text": f"Used {api_key}",
                "details": {"timeline": [{"at": 1.0, "event": "reply", "text": "Contact bob@example.org"}]},
            }
        ]
    }
    redacted = redact_payload(payload)
    assert redacted["tasks"][0]["id"] == "task-123"
    assert api_key not in redacted["tasks"][0]["text"]
    assert "bob@example.org" not in redacted["tasks"][0]["details"]["timeline"][0]["text"]


def test_redaction_enabled_env_parsing():
    assert redaction_enabled({"AGENT_BRIDGE_REDACT": "1"}) is True
    assert redaction_enabled({"AGENT_BRIDGE_REDACT": "true"}) is True
    assert redaction_enabled({}) is False
    assert redaction_enabled({"AGENT_BRIDGE_REDACT": "0"}) is False


async def test_dashboard_redacts_tasks_and_instructions_when_enabled(tmp_path):
    api_key = "sk-" + "d" * 24
    registry = AgentRegistry(
        parse_registry(
            tmp_path / "agents.json",
            {
                "agents": {
                    "remote": {"url": "http://127.0.0.1:9999", "enabled": False},
                }
            },
        )
    )
    activity = ActivityLog()
    await activity.record(
        task_id="t1", agent="remote", kind="send_message", state="completed", text=f"secret={api_key}"
    )
    app = build_dashboard_app(registry, activity, dist_dir=tmp_path / "missing", redact=True)
    client = TestClient(app)
    resp = client.get("/api/tasks")
    assert resp.status_code == 200
    body = resp.json()["tasks"][0]["text"]
    assert api_key not in body
    assert "[REDACTED_API_KEY]" in body

    from agent_bridge.activity_store import SQLiteActivityStore

    store = SQLiteActivityStore(tmp_path / "controls.sqlite3")
    store.heartbeat("ctx-1", "req-1", "remote", "t1", "input_required", f"cat {api_key}")
    auth_app = build_dashboard_app(registry, activity, dist_dir=tmp_path / "missing", bearer_token="tok", store=store, redact=True)
    auth_client = TestClient(auth_app)
    s_resp = auth_client.get("/api/acp/sessions", headers={"Authorization": "Bearer tok"})
    assert s_resp.status_code == 200
    assert api_key not in s_resp.json()["sessions"][0]["title"]
    assert "[REDACTED_API_KEY]" in s_resp.json()["sessions"][0]["title"]
