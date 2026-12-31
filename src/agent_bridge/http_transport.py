"""Optional authenticated Streamable HTTP transport for agent-bridge MCP server."""

from __future__ import annotations

import ipaddress
import os
import secrets
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse

DEFAULT_MCP_HTTP_HOST = "127.0.0.1"
DEFAULT_MCP_HTTP_PORT = 9200
DEFAULT_MCP_HTTP_PATH = "/mcp"


def resolve_transport(env: Mapping[str, str] | None = None) -> str:
    """Return ``'stdio'`` (default) or ``'http'`` from ``AGENT_BRIDGE_TRANSPORT``."""
    source = os.environ if env is None else env
    raw = source.get("AGENT_BRIDGE_TRANSPORT", "stdio").strip().lower() or "stdio"
    if raw not in {"stdio", "http"}:
        raise ValueError(f"Unsupported AGENT_BRIDGE_TRANSPORT: {raw!r} (expected 'stdio' or 'http')")
    return raw


def is_loopback_host(host: str) -> bool:
    """Return True when *host* resolves to loopback (localhost, 127.0.0.0/8, ::1)."""
    normalized = host.strip().lower().strip("[]")
    if normalized == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def validate_http_settings(*, host: str, bearer_token: str | None) -> None:
    """Refuse unauthenticated HTTP binds on non-loopback interfaces."""
    if not is_loopback_host(host) and not bearer_token:
        raise ValueError(
            "AGENT_BRIDGE_MCP_TOKEN is required when AGENT_BRIDGE_TRANSPORT=http "
            f"binds to non-loopback host {host!r}."
        )


class BearerAuthASGIMiddleware:
    """Pure-ASGI bearer token guard for Streamable HTTP MCP endpoints."""

    def __init__(self, app: Any, bearer_token: str) -> None:
        self.app = app
        self.bearer_token = bearer_token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or ())
        auth_value = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, token = auth_value.partition(" ")
        if scheme.lower() != "bearer" or not token or not secrets.compare_digest(token, self.bearer_token):
            response = JSONResponse(
                {"detail": "MCP bearer authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_http_app(
    server: Any,
    *,
    host: str = DEFAULT_MCP_HTTP_HOST,
    path: str = DEFAULT_MCP_HTTP_PATH,
    bearer_token: str | None = None,
) -> Any:
    """Build a Starlette ASGI app serving MCP over Streamable HTTP."""
    token = (bearer_token or "").strip() or None
    validate_http_settings(host=host, bearer_token=token)
    app = server.streamable_http_app(
        streamable_http_path=path,
        host=host,
        json_response=True,
        stateless_http=True,
    )
    if token:
        return BearerAuthASGIMiddleware(app, token)
    return app


def run_http_server(
    server: Any,
    *,
    host: str = DEFAULT_MCP_HTTP_HOST,
    port: int = DEFAULT_MCP_HTTP_PORT,
    path: str = DEFAULT_MCP_HTTP_PATH,
    bearer_token: str | None = None,
) -> None:
    """Serve MCP over Streamable HTTP using uvicorn."""
    app = build_http_app(server, host=host, path=path, bearer_token=bearer_token)
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit(
            "HTTP transport requires uvicorn. Install with: pip install 'agent-bridge-mcp[dashboard]'"
        ) from exc
    uvicorn.run(app, host=host, port=port, log_level="info")
