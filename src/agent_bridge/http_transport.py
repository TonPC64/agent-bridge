"""Optional authenticated Streamable HTTP transport for agent-bridge MCP server."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import time
from collections import deque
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


def parse_tokens(raw: str | None) -> dict[str, str]:
    """Parse ``AGENT_BRIDGE_MCP_TOKENS`` as JSON ``{"client": "token"}`` or ``client:token,...``."""
    value = (raw or "").strip()
    if not value:
        return {}
    if value.startswith("{"):
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("AGENT_BRIDGE_MCP_TOKENS JSON must be an object mapping client names to tokens")
        return {
            str(name).strip(): str(tok).strip()
            for name, tok in parsed.items()
            if str(name).strip() and str(tok).strip()
        }
    tokens: dict[str, str] = {}
    for pair in value.split(","):
        item = pair.strip()
        if not item:
            continue
        name, sep, tok = item.partition(":")
        if not sep or not name.strip() or not tok.strip():
            raise ValueError("Each AGENT_BRIDGE_MCP_TOKENS entry must be 'client:token'")
        tokens[name.strip()] = tok.strip()
    return tokens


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


def validate_http_settings(
    *,
    host: str,
    bearer_token: str | None,
    named_tokens: Mapping[str, str] | None = None,
) -> None:
    """Refuse unauthenticated HTTP binds on non-loopback interfaces."""
    has_auth = bool(bearer_token) or bool(named_tokens)
    if not is_loopback_host(host) and not has_auth:
        raise ValueError(
            "AGENT_BRIDGE_MCP_TOKEN is required (or AGENT_BRIDGE_MCP_TOKENS) when "
            f"AGENT_BRIDGE_TRANSPORT=http binds to non-loopback host {host!r}."
        )


class BearerAuthASGIMiddleware:
    """Pure-ASGI bearer token guard supporting single or named per-client tokens."""

    def __init__(
        self,
        app: Any,
        bearer_token: str | None = None,
        *,
        named_tokens: Mapping[str, str] | None = None,
    ) -> None:
        self.app = app
        self.bearer_token = bearer_token
        self.named_tokens = dict(named_tokens or {})

    def _authenticate(self, token: str) -> str | None:
        if not token:
            return None
        matched_client: str | None = None
        if self.bearer_token and secrets.compare_digest(token, self.bearer_token):
            matched_client = "default"
        for client_name, expected in self.named_tokens.items():
            if secrets.compare_digest(token, expected):
                matched_client = client_name
        return matched_client

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or ())
        auth_value = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, token = auth_value.partition(" ")
        client_name = self._authenticate(token) if scheme.lower() == "bearer" else None
        if client_name is None:
            response = JSONResponse(
                {"detail": "MCP bearer authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        scope = dict(scope)
        scope["agent_bridge_client"] = client_name
        await self.app(scope, receive, send)


class RateLimitASGIMiddleware:
    """Simple per-client sliding-window rate limiter (requests per minute)."""

    def __init__(self, app: Any, *, requests_per_minute: int) -> None:
        self.app = app
        self.requests_per_minute = max(1, requests_per_minute)
        self._hits: dict[str, deque[float]] = {}
        self._last_prune: float = time.monotonic()

    def _prune(self, cutoff: float, now: float) -> None:
        if now - self._last_prune < 60.0 and len(self._hits) <= 256:
            return
        stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in stale:
            del self._hits[k]
        self._last_prune = now

    def _client_key(self, scope: dict[str, Any]) -> str:
        named = scope.get("agent_bridge_client")
        if named:
            return f"client:{named}"
        client = scope.get("client")
        return f"ip:{client[0]}" if client else "ip:unknown"

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        now = time.monotonic()
        cutoff = now - 60.0
        self._prune(cutoff, now)
        key = self._client_key(scope)
        bucket = self._hits.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.requests_per_minute:
            retry_after = max(1, int(60 - (now - bucket[0])))
            response = JSONResponse(
                {"detail": "Rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
            await response(scope, receive, send)
            return
        bucket.append(now)
        await self.app(scope, receive, send)


def build_http_app(
    server: Any,
    *,
    host: str = DEFAULT_MCP_HTTP_HOST,
    path: str = DEFAULT_MCP_HTTP_PATH,
    bearer_token: str | None = None,
    named_tokens: Mapping[str, str] | None = None,
    rate_limit_rpm: int = 0,
) -> Any:
    """Build a Starlette ASGI app serving MCP over Streamable HTTP."""
    token = (bearer_token or "").strip() or None
    clients = dict(named_tokens or {})
    validate_http_settings(host=host, bearer_token=token, named_tokens=clients)
    app = server.streamable_http_app(
        streamable_http_path=path,
        host=host,
        json_response=True,
        stateless_http=True,
    )
    if rate_limit_rpm > 0:
        app = RateLimitASGIMiddleware(app, requests_per_minute=rate_limit_rpm)
    if token or clients:
        app = BearerAuthASGIMiddleware(app, token, named_tokens=clients)
    return app


def run_http_server(
    server: Any,
    *,
    host: str = DEFAULT_MCP_HTTP_HOST,
    port: int = DEFAULT_MCP_HTTP_PORT,
    path: str = DEFAULT_MCP_HTTP_PATH,
    bearer_token: str | None = None,
    named_tokens: Mapping[str, str] | None = None,
    rate_limit_rpm: int = 0,
) -> None:
    """Serve MCP over Streamable HTTP using uvicorn."""
    app = build_http_app(
        server,
        host=host,
        path=path,
        bearer_token=bearer_token,
        named_tokens=named_tokens,
        rate_limit_rpm=rate_limit_rpm,
    )
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit(
            "HTTP transport requires uvicorn. Install with: pip install 'agent-bridge-mcp[dashboard]'"
        ) from exc
    uvicorn.run(app, host=host, port=port, log_level="info")
