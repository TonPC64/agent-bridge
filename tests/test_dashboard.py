import asyncio
import contextlib
import json
import threading
import time

from a2a.types import AgentCard
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from agent_bridge.activity import ActivityLog
from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.activity_writer import ActivityWriter
from agent_bridge.config import AgentEntry, Registry
from agent_bridge.dashboard import build_dashboard_app
from agent_bridge.dashboard_service import build_poll_task
from agent_bridge.registry import AgentRegistry


def fake_registry(**agents):
    async def fetch(entry):
        if entry.name == "bad":
            raise RuntimeError("refused")
        return AgentCard(name=entry.name, description="d", version="1.0.0")

    return AgentRegistry(
        Registry(
            path=None,
            agents={n: AgentEntry(name=n, url=u, headers={}) for n, u in agents.items()},
        ),
        fetch_card=fetch,
    )


def test_get_agents_returns_reachability_and_errors():
    registry = fake_registry(good="http://x", bad="http://y")
    app = build_dashboard_app(registry, ActivityLog())
    client = TestClient(app)

    response = client.get("/api/agents")

    assert response.status_code == 200
    agents = {a["name"]: a for a in response.json()["agents"]}
    assert agents["good"]["reachable"] is True
    assert agents["bad"]["reachable"] is False
    assert "refused" in agents["bad"]["error"]


def test_get_tasks_returns_recorded_activity():
    registry = fake_registry()
    activity = ActivityLog()
    asyncio.run(
        activity.record(
            task_id="t1", agent="planner", kind="send_message", state="completed", text="done"
        )
    )
    app = build_dashboard_app(registry, activity)
    client = TestClient(app)

    response = client.get("/api/tasks")

    assert response.status_code == 200
    tasks = response.json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["id"] == "t1"
    assert tasks[0]["agent"] == "planner"
    assert tasks[0]["kind"] == "send_message"
    assert tasks[0]["state"] == "completed"
    assert tasks[0]["text"] == "done"


def test_get_tasks_identifies_inbound_source_and_handler(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    ActivityWriter("codex-co-developer", store).record(
        "task-1", source="copilot", state="working", text="received"
    )
    activity = ActivityLog()
    asyncio.run(build_poll_task(store, activity, hermes_audit_path=tmp_path / "missing")())

    task = TestClient(build_dashboard_app(fake_registry(), activity)).get("/api/tasks").json()["tasks"][0]

    assert task["source"] == "copilot"
    assert task["destination"] == "codex-co-developer"


def test_get_tasks_includes_hermes_audit_activity(tmp_path):
    audit = tmp_path / "a2a_audit.jsonl"
    audit.write_text(
        json.dumps(
            {
                "ts": 123.0,
                "direction": "outbound",
                "peer": "codex",
                "task_id": "task-test",
                "summary": "Inspect the dashboard",
            }
        )
        + "\n"
    )
    activity = ActivityLog()
    asyncio.run(
        build_poll_task(
            SQLiteActivityStore(tmp_path / "activity.sqlite3"), activity, hermes_audit_path=audit
        )()
    )

    response = TestClient(build_dashboard_app(fake_registry(), activity)).get("/api/tasks")

    assert response.status_code == 200
    assert response.json()["tasks"] == [
        {
            "id": "hermes:task-test",
            "agent": "codex",
            "kind": "a2a_call",
            "state": "recorded",
            "text": "Inspect the dashboard",
            "created_at": 123.0,
            "updated_at": 123.0,
            "source": "hermes",
            "destination": "codex",
        }
    ]


def test_root_without_build_returns_helpful_404(tmp_path):
    registry = fake_registry()
    app = build_dashboard_app(registry, ActivityLog(), dist_dir=tmp_path / "missing")
    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 404
    assert "not built" in response.json()["error"]


def test_root_with_build_serves_index_html(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>dashboard</body></html>")

    registry = fake_registry()
    app = build_dashboard_app(registry, ActivityLog(), dist_dir=dist)
    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 200
    assert "dashboard" in response.text


def test_dashboard_token_protects_html_api_static_and_sse(tmp_path):
    """Removing auth from the shared middleware must expose every dashboard route."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>dashboard</html>")
    (dist / "app.js").write_text("console.log('dashboard')")
    (dist / "favicon.svg").write_text("<svg/>")
    client = TestClient(
        build_dashboard_app(fake_registry(), ActivityLog(), dist_dir=dist, bearer_token="test-token")
    )

    assert client.get("/").status_code == 200
    assert "Agent Bridge" in client.get("/").text
    assert client.get("/app.js").status_code == 200
    assert "Agent Bridge" in client.get("/app.js").text
    assert client.get("/favicon.svg", follow_redirects=False).status_code == 303
    assert '<img src="data:image/svg+xml;base64,PHN2Zy8+"' in client.get("/login").text
    assert client.get("/api/tasks").status_code == 401
    assert client.get("/api/tasks/events").status_code == 401

    response = client.post("/login", data={"token": "test-token"}, follow_redirects=False)
    assert response.status_code == 303
    assert "httponly" in response.headers["set-cookie"].lower()

    assert client.get("/").text == "<html>dashboard</html>"
    assert client.get("/app.js").text == "console.log('dashboard')"
    assert client.get("/favicon.svg").text == "<svg/>"
    assert client.get("/api/tasks").status_code == 200


def test_local_dashboard_access_is_opt_in_and_limited_to_loopback():
    origin = "https://bridge.localhost"
    local = {"base_url": origin, "client": ("127.0.0.1", 12345)}
    options = {"bearer_token": "test-token"}
    app = build_dashboard_app(fake_registry(), ActivityLog(), **options)
    assert TestClient(app, **local).get("/api/tasks").status_code == 401

    app = build_dashboard_app(fake_registry(), ActivityLog(), **options, local_origins=(origin,))
    client = TestClient(app, **local)
    assert client.get("/login", follow_redirects=False).headers["location"] == "/"
    assert client.get("/api/tasks").status_code == 200
    assert client.get("https://Bridge.localhost/api/tasks").status_code == 200
    assert client.get("https://bridge.localhost:443/api/tasks").status_code == 200
    assert not client.cookies
    path = "/api/manage/agent"
    headers = {"X-Agent-Bridge": "1", "Origin": origin, "X-Forwarded-For": "::1"}
    assert client.get(path, headers=headers).status_code == 200
    assert client.get(path).status_code == 403
    assert client.get(path, headers={**headers, "Origin": "https://other.localhost"}).status_code == 401
    assert client.get(path, headers={**headers, "Origin": ""}).status_code == 401
    assert client.get(path, headers={**headers, "Origin": "null"}).status_code == 401
    assert client.get(path, headers={**headers, "X-Forwarded-For": "192.0.2.1, ::1"}).status_code == 401
    assert client.get(path, headers={**headers, "Forwarded": "for=203.0.113.5"}).status_code == 401
    assert client.get(path, headers={**headers, "X-Real-IP": "203.0.113.5"}).status_code == 401
    assert client.get(path, headers={**headers, "Via": "1.1 proxy"}).status_code == 401
    assert client.post(
        "/api/agents/refresh",
        headers={"X-Agent-Bridge": "1", "Origin": origin, "Sec-Fetch-Site": "cross-site"},
    ).status_code == 401
    assert client.get("https://other.localhost/api/tasks").status_code == 401
    assert client.get("https://example.org/api/tasks").status_code == 401
    remote = TestClient(app, base_url=origin, client=("192.0.2.1", 12345))
    assert remote.get("/api/tasks").status_code == 401
    assert remote.get("/api/tasks", headers={"Authorization": "Bearer test-token"}).status_code == 200
    ipv4_mapped = TestClient(app, base_url=origin, client=("::ffff:127.0.0.1", 12345))
    assert ipv4_mapped.get("/api/tasks").status_code == 200


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://example.org",
        "http://127.0.0.1:9100",
        "http://[::1]:9100",
        "https://bridge.localhost/",
        "https://bridge.localhost/app",
        "https://a.localhost,https://b.localhost",
        "https://user:pass@bridge.localhost",
    ],
)
def test_local_dashboard_rejects_invalid_origins(bad_origin):
    with pytest.raises(ValueError, match="Invalid local dashboard origin"):
        build_dashboard_app(fake_registry(), ActivityLog(), bearer_token="test-token", local_origins=(bad_origin,))


def test_dashboard_login_is_accessible_and_does_not_echo_invalid_tokens():
    client = TestClient(build_dashboard_app(fake_registry(), ActivityLog(), bearer_token="test-token"))

    form = client.get("/login")
    assert form.status_code == 200
    assert '<label for="dashboard-token">Dashboard token</label>' in form.text
    assert 'autocomplete="current-password"' in form.text
    assert 'name="token"' in form.text
    assert 'value=' not in form.text

    failed = client.post("/login", data={"token": "wrong-token"})
    assert failed.status_code == 401
    assert 'role="alert"' in failed.text
    assert "Invalid dashboard token" in failed.text
    assert "wrong-token" not in failed.text


def test_dashboard_login_redirects_without_a_token():
    """Removing the no-token branch must not restore the login credential path."""
    client = TestClient(build_dashboard_app(fake_registry(), ActivityLog()))

    form = client.get("/login", follow_redirects=False)
    submitted = client.post("/login", content="not-a-form", follow_redirects=False)

    assert form.status_code == 303
    assert submitted.status_code == 303
    assert form.headers["location"] == "/"
    assert submitted.headers["location"] == "/"


def test_dashboard_token_accepts_bearer_header_without_logging_in():
    app = build_dashboard_app(fake_registry(), ActivityLog(), bearer_token="test-token")
    client = TestClient(app)

    response = client.get("/api/tasks", headers={"Authorization": "Bearer test-token"})

    assert response.status_code == 200


async def event_stream(app, path: str):
    route = next(route for route in app.routes if route.path == path)
    request = Request({"type": "http", "method": "GET", "path": path, "headers": []})
    return await route.endpoint(request)


async def next_event(response):
    chunk = await response.body_iterator.__anext__()
    lines = dict(line.split(": ", 1) for line in chunk.decode().strip().splitlines())
    return lines["event"], json.loads(lines["data"])


async def test_task_stream_sends_initial_snapshot_and_record_update():
    registry = fake_registry()
    activity = ActivityLog()
    app = build_dashboard_app(registry, activity)
    response = await event_stream(app, "/api/tasks/events")

    assert await next_event(response) == ("tasks", {"tasks": []})

    await activity.record(
        task_id="t1", agent="planner", kind="send_message", state="completed", text="done",
        usage={"total_tokens": 42},
    )
    event, data = await next_event(response)
    assert event == "tasks"
    assert data["tasks"][0]["id"] == "t1"
    assert data["tasks"][0]["usage"] == {"total_tokens": 42}
    assert data == TestClient(app).get("/api/tasks").json()
    await activity.record(task_id="t1", agent="planner", kind="get_task", state="completed", text="done")
    _, data = await next_event(response)
    assert data["tasks"][0]["usage"] == {"total_tokens": 42}

    await response.body_iterator.aclose()


async def test_task_stream_sends_working_heartbeat_and_terminal_snapshots():
    """Each ActivityLog update must reach SSE clients without waiting for a poll."""
    activity = ActivityLog()
    app = build_dashboard_app(fake_registry(), activity)
    response = await event_stream(app, "/api/tasks/events")
    assert await next_event(response) == ("tasks", {"tasks": []})

    for state, text in [("working", "started"), ("working", "still working"), ("completed", "done")]:
        await activity.record(
            task_id="t1", agent="planner", kind="send_message", state=state, text=text
        )
        event, data = await next_event(response)
        assert event == "tasks"
        assert data["tasks"][0]["state"] == state
        assert data["tasks"][0]["text"] == text

    await response.body_iterator.aclose()


async def test_agent_stream_sends_initial_snapshot_and_add_update():
    registry = fake_registry()
    app = build_dashboard_app(registry, ActivityLog())
    response = await event_stream(app, "/api/agents/events")

    assert await next_event(response) == ("agents", {"agents": []})

    await registry.add("planner", "http://x", None, persist=False)
    event, data = await next_event(response)
    assert event == "agents"
    assert data["agents"] == [
        {
            "name": "planner",
            "configured_url": "http://x",
            "reachable": True,
            "enabled": True,
            "description": "d",
            "version": "1.0.0",
            "url": None,
            "streaming": False,
            "input_modes": [],
            "output_modes": [],
            "skills": [],
        }
    ]

    await response.body_iterator.aclose()
    assert registry.subscriber_count == 0


async def test_closing_task_stream_unsubscribes_it():
    activity = ActivityLog()
    app = build_dashboard_app(fake_registry(), activity)
    response = await event_stream(app, "/api/tasks/events")
    await next_event(response)
    await response.body_iterator.aclose()

    await activity.record(
        task_id="t1", agent="planner", kind="send_message", state="completed", text="done"
    )
    assert activity.subscriber_count == 0


def test_activity_publish_from_another_thread_notifies_subscriber():
    activity = ActivityLog()
    subscriber = activity.subscribe()

    def record() -> None:
        asyncio.run(
            activity.record(
                task_id="t1", agent="planner", kind="send_message", state="completed", text="done"
            )
        )

    thread = threading.Thread(target=record)
    thread.start()
    thread.join(timeout=1)

    assert not thread.is_alive()
    assert subscriber.get(timeout=1)["tasks"][0]["id"] == "t1"
    activity.unsubscribe(subscriber)


async def test_task_stream_cancellation_does_not_leave_blocked_worker_thread():
    """The SSE generator's wait must be interruptible so the process can shut down.

    Regression test for: cancelling the SSE stream task used to leave an
    ``asyncio_*`` worker thread permanently blocked inside
    ``subscriber.get()`` (no timeout), which made
    ``loop.shutdown_default_executor()`` hang forever and prevented the
    dashboard process from exiting on SIGINT.
    """
    activity = ActivityLog()
    app = build_dashboard_app(fake_registry(), activity)
    response = await event_stream(app, "/api/tasks/events")

    # Consume the initial snapshot so the generator is parked on the
    # blocking wait for the next update (no publish is pending).
    assert await next_event(response) == ("tasks", {"tasks": []})

    before_workers = {th.ident for th in threading.enumerate()}

    task = asyncio.ensure_future(response.body_iterator.__anext__())
    await asyncio.sleep(0.05)
    task.cancel()

    # A prompt cancellation must not hang. With the old unbounded
    # `subscriber.get()`, this wait_for would time out because cancelling
    # the asyncio task does not unblock the underlying OS thread.
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(task, timeout=2)

    await response.body_iterator.aclose()
    activity.unsubscribe(activity.subscribe())  # no-op safety, keeps counts sane

    # The real property under test: no lingering worker thread stuck on the
    # queue, and the executor can be shut down promptly.
    await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), timeout=2)

    after_workers = {th.ident for th in threading.enumerate()}
    leaked = after_workers - before_workers
    assert not leaked, f"worker thread(s) left running after cancellation: {leaked}"


async def test_task_stream_push_latency_stays_fast():
    """Publishing a snapshot must reach a connected client almost immediately.

    Guards against a fix that turns the interruptible wait into a slow poll.
    """
    activity = ActivityLog()
    app = build_dashboard_app(fake_registry(), activity)
    response = await event_stream(app, "/api/tasks/events")
    assert await next_event(response) == ("tasks", {"tasks": []})

    start = time.monotonic()
    await activity.record(
        task_id="t1", agent="planner", kind="send_message", state="completed", text="done"
    )
    event, data = await asyncio.wait_for(next_event(response), timeout=1)
    elapsed = time.monotonic() - start

    assert event == "tasks"
    assert data["tasks"][0]["id"] == "t1"
    assert elapsed < 1.0

    await response.body_iterator.aclose()


def test_index_html_is_revalidated_but_assets_are_not(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "assets" / "app.js").write_text("x")
    client = TestClient(build_dashboard_app(fake_registry(), ActivityLog(), dist_dir=tmp_path))

    assert client.get("/").headers["cache-control"] == "no-cache"
    assert "no-cache" not in client.get("/assets/app.js").headers.get("cache-control", "")


def test_session_actions_require_auth_current_request_and_same_origin(tmp_path, monkeypatch):
    store = SQLiteActivityStore(tmp_path / "controls.db")
    registry = fake_registry()
    store.heartbeat("ctx", "id", "worker", "t", "input_required", "Read docs")
    url = "/api/acp/sessions"
    action = url + "/id"
    allow = {"decision": "allow_once"}
    headers = {"X-ACP-Control": "1", "Authorization": "Bearer test"}
    public = TestClient(build_dashboard_app(registry, ActivityLog(), store=store))
    assert public.get(url).json() == {"sessions": []}
    assert public.post(action, headers=headers, json=allow).status_code == 403
    api = TestClient(build_dashboard_app(registry, ActivityLog(), store=store, bearer_token="test"))
    assert api.get(url).status_code == 401
    assert api.post(action, json=allow).status_code == 401
    assert api.post(action, headers={"Authorization": "Bearer test"}, json=allow).status_code == 403
    api.headers.update(headers)
    assert api.post(action, headers={"Origin": "https://example.invalid"}, json=allow).status_code == 403
    assert api.post(action, json={"decision": "allow_always"}).status_code == 409
    assert api.get(url).json()["sessions"][0]["title"] == "Read docs"
    assert api.post(action, json=allow).status_code == 202
    store.heartbeat("ctx", "id", "worker", "t", "input_required", "Read docs")
    assert api.post(action, json=allow).status_code == 409
    assert store.decision("id") == "allow_once"
    store.heartbeat("ctx", "next", "worker", "t", "working", "")
    assert store.decision("id") is None and store.decision("next") is None
    assert not store.decide("next", "allow_once")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 20)
    assert store.controls() == [] and not store.decide("next", "close")
