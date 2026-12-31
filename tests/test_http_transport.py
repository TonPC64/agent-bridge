import pytest
from starlette.testclient import TestClient

from agent_bridge.activity import ActivityLog
from agent_bridge.config import Registry
from agent_bridge.http_transport import (
    build_http_app,
    is_loopback_host,
    resolve_transport,
    validate_http_settings,
)
from agent_bridge.registry import AgentRegistry
from agent_bridge.server import build_server


def test_resolve_transport_defaults_and_validation():
    assert resolve_transport({}) == "stdio"
    assert resolve_transport({"AGENT_BRIDGE_TRANSPORT": "HTTP"}) == "http"
    assert resolve_transport({"AGENT_BRIDGE_TRANSPORT": "stdio"}) == "stdio"
    with pytest.raises(ValueError, match="Unsupported AGENT_BRIDGE_TRANSPORT"):
        resolve_transport({"AGENT_BRIDGE_TRANSPORT": "grpc"})


@pytest.mark.parametrize("host,expected", [("127.0.0.1", True), ("::1", True), ("localhost", True), ("::ffff:127.0.0.1", True), ("0.0.0.0", False), ("192.168.1.10", False)])
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected


def test_validate_http_settings_requires_token_on_non_loopback():
    validate_http_settings(host="127.0.0.1", bearer_token=None)
    validate_http_settings(host="0.0.0.0", bearer_token="strong-token")
    with pytest.raises(ValueError, match="AGENT_BRIDGE_MCP_TOKEN is required"):
        validate_http_settings(host="0.0.0.0", bearer_token=None)


def test_streamable_http_auth_and_initialize_and_tool_call():
    server = build_server(AgentRegistry(Registry(path=None, agents={})), ActivityLog())
    app = build_http_app(server, host="127.0.0.1", bearer_token="secret-token")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0.0"},
        },
    }
    list_agents_body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "a2a_list_agents", "arguments": {}},
    }

    with TestClient(app, base_url="http://127.0.0.1:9200") as client:
        unauth = client.post("/mcp", json=init_body, headers=headers)
        assert unauth.status_code == 401
        assert unauth.headers["www-authenticate"] == "Bearer"

        wrong = client.post("/mcp", json=init_body, headers={**headers, "Authorization": "Bearer wrong"})
        assert wrong.status_code == 401

        auth_headers = {**headers, "Authorization": "Bearer secret-token"}
        init_res = client.post("/mcp", json=init_body, headers=auth_headers)
        assert init_res.status_code == 200
        init_payload = init_res.json()
        assert init_payload["id"] == 1
        assert "result" in init_payload

        call_res = client.post("/mcp", json=list_agents_body, headers=auth_headers)
        assert call_res.status_code == 200
        call_payload = call_res.json()
        assert call_payload["id"] == 2
        assert "result" in call_payload
