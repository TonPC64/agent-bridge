"""FastAPI app exposing agent status and task history for the dashboard UI."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import queue
import secrets
from contextlib import asynccontextmanager, suppress
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from agent_bridge.activity import ActivityLog
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.acp_client import AcpTasks
from agent_bridge.config import ConfigError, set_enabled
from agent_bridge.dashboard_actions import Change, Prompt, change_agent, editable, playground
from agent_bridge.redaction import redact_payload, redaction_enabled
from agent_bridge.registry import AgentRegistry, resolved_agent_summary

_PACKAGE_DIST_DIR = Path(__file__).resolve().parent / "dashboard_dist"
_SOURCE_DIST_DIR = Path(__file__).resolve().parent.parent.parent / "dashboard" / "dist"
DIST_DIR = _PACKAGE_DIST_DIR if _PACKAGE_DIST_DIR.is_dir() else _SOURCE_DIST_DIR

# How long each blocking `Queue.get()` slice waits before giving control back
# to the event loop. A published snapshot is delivered as soon as it arrives
# (queue.get returns immediately once an item is available), so this value
# only bounds worst-case *shutdown/cancellation* latency, not push latency.
# 200ms is short enough that Ctrl+C/SIGINT shutdown feels instant while still
# avoiding a busy loop.
_QUEUE_POLL_INTERVAL_SECONDS = 0.2


def _login_page(logo_url: str, error: bool = False) -> str:
    icon = f'<link rel="icon" type="image/svg+xml" href="{logo_url}">' if logo_url else ""
    logo = f'<img src="{logo_url}" alt="" width="56" height="56">' if logo_url else ""
    error_message = (
        '<p class="login-error" id="login-error" role="alert">Invalid dashboard token. Try again.</p>'
        if error
        else ""
    )
    described_by = ' aria-describedby="login-error"' if error else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
{icon}
<title>Sign in · Agent Bridge</title><style>
:root {{ color:#edf6ff; background:#071226; font-family:Inter,ui-sans-serif,system-ui,sans-serif; font-synthesis:none; }}
* {{ box-sizing:border-box; }}
body {{ display:grid; min-height:100vh; min-height:100dvh; place-items:center; margin:0; padding:1rem;
    background:radial-gradient(ellipse at 25% 22%,#14688450,transparent 55%),
    radial-gradient(ellipse at 80% 80%,#503ba444,transparent 55%),#071226; }}
.login-card {{ width:min(100%,26rem); min-width:0; padding:clamp(1.25rem,6vw,2.25rem);
    border:1px solid #d8f4ff36; border-radius:1.5rem;
    background:linear-gradient(135deg,#b6eaff14,#a58dff0a),#0d203bd9;
    box-shadow:inset 0 1px #ffffff17,0 1.5rem 4rem #0004; }}
.login-card img {{ display:block; margin:0 auto 1rem; }}
h1 {{ margin:0; font-size:clamp(1.65rem,7vw,2rem); line-height:1.2; font-weight:650; text-align:center; }}
.lede {{ margin:.5rem 0 1.75rem; color:#bfcee1; font-size:.94rem; line-height:1.5; text-align:center; text-wrap:balance; }}
form {{ display:grid; gap:.55rem; }}
label {{ font-size:.9rem; font-weight:600; }}
input,button {{ width:100%; min-width:0; min-height:3rem; padding:.7rem .9rem; border-radius:.75rem; font:inherit; }}
input {{ background:#06152c; color:inherit; border:1px solid #6683a2; }}
input:focus {{ outline:2px solid #94e5ff; outline-offset:-2px; box-shadow:0 0 0 4px #70dfff1a; }}
button {{ margin-top:.7rem; border:0; color:#071226; background:#a5eaff; font-weight:650; cursor:pointer; }}
button:focus-visible {{ outline:2px solid #a5eaff; outline-offset:3px; }}
button:hover {{ background:#c3f2ff; }}
.login-error {{ margin:0 0 1rem; color:#ffcbd0; line-height:1.4; }}
</style></head><body><main class="login-card">
{logo}
<h1>Agent Bridge</h1>
<p class="lede">Sign in to manage agents and view activity.</p>
{error_message}
<form method="post">
<label for="dashboard-token">Dashboard token</label>
<input id="dashboard-token" name="token" type="password" autocomplete="current-password" required autofocus{described_by}>
<button type="submit">Sign in</button>
</form>
</main></body></html>"""


async def _wait_for_next(subscriber: "queue.Queue[dict]") -> dict:
    """Block for the next published snapshot without wedging a worker thread.

    ``subscriber.get()`` with no timeout blocks its OS worker thread
    indefinitely; cancelling the awaiting asyncio task does not unblock that
    thread, which used to hang process shutdown forever inside
    ``loop.shutdown_default_executor()``. Waiting in short timed slices lets
    each worker-thread call return on its own, so cancellation is observed
    between slices and the executor can be joined promptly.
    """
    while True:
        try:
            return await asyncio.to_thread(subscriber.get, True, _QUEUE_POLL_INTERVAL_SECONDS)
        except queue.Empty:
            continue


def _is_loopback_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _normalize_origin(raw: str) -> str:
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or not (host == "localhost" or host.endswith(".localhost"))
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(
            f"Invalid local dashboard origin {raw!r}: must be http(s)://localhost or *.localhost with no path."
        )
    port = parsed.port
    default_port = 80 if parsed.scheme == "http" else 443
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    return f"{parsed.scheme}://{netloc}"


def normalize_local_origins(origins: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(_normalize_origin(entry) for entry in origins)


def build_dashboard_app(
    registry: AgentRegistry,
    activity: ActivityLog,
    dist_dir: Path | None = None,
    bearer_token: str | None = None,
    store: SQLiteActivityStore | None = None,
    redact: bool | None = None,
    local_origins: tuple[str, ...] = (),
) -> FastAPI:
    dist_dir = dist_dir if dist_dir is not None else DIST_DIR
    should_redact = redaction_enabled() if redact is None else redact
    allowed_local_origins = normalize_local_origins(local_origins)
    acp = AcpTasks(store)
    prompt_log = ActivityLog(store=store) if store else activity

    async def monitor_health():
        while True:
            await asyncio.sleep(60)
            if registry.subscriber_count:
                with suppress(ConfigError, OSError):
                    await registry.resolve_all(refresh=True)

    @asynccontextmanager
    async def lifespan(_app):
        monitor = asyncio.create_task(monitor_health())
        try:
            yield
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            await acp.close()

    app = FastAPI(title="Agent Bridge dashboard", lifespan=lifespan)

    def local_access(request: Request) -> bool:
        if not allowed_local_origins or not request.client or not _is_loopback_ip(request.client.host):
            return False
        if any(request.headers.get(h) for h in ("forwarded", "x-real-ip", "via")):
            return False
        if request.method not in ("GET", "HEAD"):
            fetch_site = request.headers.get("sec-fetch-site")
            if fetch_site is not None and fetch_site != "same-origin":
                return False
        raw_origin = str(request.base_url).rstrip("/")
        try:
            origin = _normalize_origin(raw_origin)
        except ValueError:
            return False
        req_origin = request.headers.get("origin")
        if req_origin is not None:
            try:
                if _normalize_origin(req_origin) != origin:
                    return False
            except ValueError:
                return False
        return (
            origin in allowed_local_origins
            and all(
                _is_loopback_ip(ip)
                for chain in request.headers.getlist("x-forwarded-for")
                for ip in chain.split(",")
            )
        )

    def authenticated(request: Request) -> bool:
        if local_access(request):
            return True
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        supplied_token = token if scheme.lower() == "bearer" else request.cookies.get("dashboard_token", "")
        return bool(supplied_token) and secrets.compare_digest(supplied_token, bearer_token or "")

    @app.middleware("http")
    async def require_dashboard_token(request: Request, call_next):
        if not bearer_token or request.url.path == "/login" or authenticated(request):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"detail": "Dashboard authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return RedirectResponse("/login", status_code=303)

    @app.middleware("http")
    async def revalidate_html(request: Request, call_next):
        # Hashed /assets/* can be cached forever, but index.html must be re-checked
        # or a browser keeps loading an old bundle after a rebuild.
        response = await call_next(request)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Cache-Control"] = "no-cache"
        return response

    # Embed the logo so static files stay behind authentication.
    logo_path = dist_dir / "favicon.svg"
    logo_url = ""
    if bearer_token and logo_path.is_file():
        logo_url = "data:image/svg+xml;base64," + base64.b64encode(logo_path.read_bytes()).decode("ascii")

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if not bearer_token or local_access(request):
            return RedirectResponse("/", status_code=303)
        return _login_page(logo_url)

    @app.post("/login")
    async def login(request: Request):
        if not bearer_token:
            return RedirectResponse("/", status_code=303)
        token = parse_qs((await request.body()).decode()).get("token", [""])[0]
        if not secrets.compare_digest(token, bearer_token):
            return HTMLResponse(_login_page(logo_url, error=True), status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            "dashboard_token",
            bearer_token,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    @app.get("/api/acp/sessions")
    def sessions():
        return maybe_redact({"sessions": store.controls() if bearer_token and store else []})

    @app.get("/api/acp/sessions/history")
    def session_history():
        return maybe_redact({"history": store.list_sessions() if bearer_token and store else []})

    @app.get("/api/workflows")
    def paused_workflows():
        return maybe_redact({"workflows": store.list_workflows() if bearer_token and store else []})

    @app.post("/api/acp/sessions/{request_id}")
    async def decide(request_id: str, request: Request):
        if not bearer_token or not store or request.headers.get("x-acp-control") != "1":
            return JSONResponse({"detail": "Authenticated dashboard controls required"}, status_code=403)
        if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
            return JSONResponse({"detail": "Cross-origin action denied"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        decision = body.get("decision") if isinstance(body, dict) else None
        if not isinstance(decision, str) or not store.decide(request_id, decision):
            return JSONResponse({"detail": "Invalid or expired decision"}, status_code=409)
        return JSONResponse({"accepted": True}, status_code=202)

    def same_origin(request: Request):
        if (request.headers.get("x-agent-bridge") != "1"
                or request.headers.get("origin") not in (None, str(request.base_url).rstrip("/"))):
            raise HTTPException(403, "Cross-origin action denied")

    def require_management(request: Request):
        if not bearer_token or not authenticated(request):
            raise HTTPException(403, "Set AGENT_BRIDGE_DASHBOARD_TOKEN and restart the dashboard to use these tools.")
        same_origin(request)

    def config_path() -> Path:
        if registry.config_path is None:
            raise HTTPException(409, "No registry file configured.")
        return registry.config_path

    @app.get("/api/manage/agent", dependencies=[Depends(require_management)])
    async def read_agent(name: str | None = None):
        if name is None:
            return {"agent": {"name": "", "url": ""}}
        return JSONResponse(editable(config_path(), name), headers={"Cache-Control": "no-store"})

    @app.post("/api/manage/agent", dependencies=[Depends(require_management)])
    async def save_agent(change: Change):
        change_agent(config_path(), change)
        return await agent_snapshot()

    @app.post("/api/manage/prompt", dependencies=[Depends(require_management)])
    async def send_prompt(prompt: Prompt):
        return await playground(prompt, registry, prompt_log, acp)

    @app.post("/api/agents/refresh")
    async def refresh(request: Request):
        same_origin(request)
        await registry.resolve_all(refresh=True)
        return {"checked": True}

    @app.get("/api/agents")
    async def get_agents() -> dict:
        return await agent_snapshot()

    @app.get("/api/tasks")
    async def get_tasks() -> dict:
        return await task_snapshot()

    @app.post("/api/agents/{name}/enabled")
    async def set_agent_enabled(name: str, request: Request) -> JSONResponse:
        # Require JSON so a cross-site form post (no CORS preflight) cannot flip agents.
        if not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"detail": "Content-Type must be application/json"}, status_code=415)
        body = await request.json()
        path = registry.config_path
        if path is None or not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            return JSONResponse({"detail": 'Expected {"enabled": true|false}'}, status_code=400)
        try:
            set_enabled(path, name, body["enabled"])
        except KeyError:
            return JSONResponse({"detail": f'Unknown agent "{name}"'}, status_code=404)
        except (OSError, ConfigError):
            raise HTTPException(409, "Could not update the registry.") from None
        return JSONResponse(await agent_snapshot())

    def maybe_redact(snapshot: dict) -> dict:
        return redact_payload(snapshot) if should_redact else snapshot

    async def agent_snapshot() -> dict:
        return maybe_redact({
            "agents": [
                resolved_agent_summary(item) for item in await registry.resolve_all(refresh=False)
            ]
        })

    async def task_snapshot() -> dict:
        return maybe_redact({"tasks": [entry.to_dict() for entry in await activity.list()]})

    def stream(event: str, owner, initial_snapshot):
        async def events():
            subscribe_async = getattr(owner, "subscribe_async", None)
            if subscribe_async is not None:
                subscriber, ready = subscribe_async(asyncio.get_running_loop())
            else:
                subscriber, ready = owner.subscribe(), None
            try:
                yield encode_sse(event, await initial_snapshot())
                while True:
                    if ready is None:
                        yield encode_sse(event, maybe_redact(await _wait_for_next(subscriber)))
                        continue
                    while True:
                        try:
                            snapshot = subscriber.get_nowait()
                            break
                        except queue.Empty:
                            ready.clear()
                            try:
                                snapshot = subscriber.get_nowait()
                                break
                            except queue.Empty:
                                await ready.wait()
                    yield encode_sse(event, maybe_redact(snapshot))
            finally:
                owner.unsubscribe(subscriber)

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/api/agents/events")
    async def stream_agents(request: Request) -> StreamingResponse:
        return stream("agents", registry, agent_snapshot)

    @app.get("/api/tasks/events")
    async def stream_tasks(request: Request) -> StreamingResponse:
        return stream("tasks", activity, task_snapshot)

    if dist_dir.is_dir():
        app.mount("/", StaticFiles(directory=dist_dir, html=True), name="dashboard")
    else:

        @app.get("/")
        async def missing_build() -> JSONResponse:
            return JSONResponse(
                {"error": f"Dashboard frontend not built. Expected files in {dist_dir}."},
                status_code=404,
            )

    return app


def encode_sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
