"""MCP server exposing remote A2A agents as tools."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version as pkg_version

import anyio
from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.runner import serve_loop
from mcp.server.stdio import stdio_server

from agent_bridge import client, telemetry
from agent_bridge.acp_client import AcpTasks
from agent_bridge.activity import ActivityLog
from agent_bridge.activity_store import SQLiteActivityStore, resolve_activity_db_path
from agent_bridge.artifacts import ArtifactStore, DEFAULT_PAGE_LIMIT
from agent_bridge.config import AgentEntry, ConfigError, load_registry, resolve_config_path
from agent_bridge.mcp_tasks import MCP_TASKS_EXTENSION_ID, map_a2a_state_to_mcp, mcp_tasks_enabled
from agent_bridge.registry import (
    AgentDisabledError,
    AgentRegistry,
    AgentUnreachableError,
    UnknownAgentError,
    resolved_agent_summary,
)

CLIENT_NAME = os.environ.get("AGENT_BRIDGE_CLIENT_NAME", "agent-bridge").strip() or "agent-bridge"
INSTRUCTIONS = (
    "Call remote A2A (Agent2Agent) and local ACP agents. Start with a2a_list_agents to see "
    "which agents exist and what they can do. Use a2a_send_message to ask one "
    "to do something. If a call returns done=false with a task_id, the agent is "
    "still working. Poll a2a_get_task with that id. If it returns "
    'state="input_required", reply by calling a2a_send_message again with the '
    "same task_id. For ACP permissions follow the dashboard prompt or ask the user. "
    "Never approve automatically. Resume a paused workflow with a2a_run_workflow(workflow_id=...)."
)
SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
    "2026-07-28",
)


def _dashboard_enabled() -> bool:
    return os.environ.get("AGENT_BRIDGE_DASHBOARD", "").strip().lower() in {"1", "true", "yes", "on"}


def build_activity_log() -> ActivityLog:
    """Build the bridge's ActivityLog, backed by the shared SQLite store when
    AGENT_BRIDGE_DASHBOARD=1 so the standalone agent-bridge-dashboard process
    (see dashboard_service.py) can see this process's activity. Unset (the
    default) keeps activity in-memory only -- no SQLite file is touched.
    """
    if not _dashboard_enabled():
        return ActivityLog()
    try:
        return ActivityLog(store=SQLiteActivityStore(resolve_activity_db_path()))
    except Exception as exc:
        print(
            f"agent-bridge: dashboard activity persistence disabled -- "
            f"could not open activity store: {exc}",
            file=sys.stderr,
        )
        return ActivityLog()


def _bridge_version() -> str:
    try:
        return pkg_version("agent-bridge-mcp")
    except PackageNotFoundError:
        return "unknown"


@dataclass
class Workflow:
    agents: list[AgentEntry]
    message: str
    steps: list[dict] = field(default_factory=list)
    task_id: str | None = None

    def to_payload(self) -> dict:
        return {
            "agents": [entry.name for entry in self.agents],
            "message": self.message,
            "steps": self.steps,
            "task_id": self.task_id,
        }


def build_server(
    registry: AgentRegistry,
    activity: ActivityLog | None = None,
    artifacts: ArtifactStore | None = None,
) -> MCPServer:
    activity = activity if activity is not None else ActivityLog()
    artifacts = artifacts if artifacts is not None else ArtifactStore()
    controls = os.environ.get("AGENT_BRIDGE_ACP_CONTROLS") == "1"
    acp = AcpTasks(activity.store if controls else None, metadata_store=activity.store)
    paused: dict[str, Workflow] = {}

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            await acp.close()

    server = MCPServer(name="agent-bridge", instructions=INSTRUCTIONS, lifespan=lifespan)

    _orig_tool = server.tool

    def _tool(*dargs, **dkwargs):
        register = _orig_tool(*dargs, **dkwargs)

        def decorator(fn):
            import functools

            @functools.wraps(fn)
            async def wrapped(*args, **kwargs):
                try:
                    return await fn(*args, **kwargs)
                except ToolError:
                    raise
                except (
                    ValueError,
                    ConfigError,
                    UnknownAgentError,
                    AgentDisabledError,
                    AgentUnreachableError,
                    KeyError,
                    FileNotFoundError,
                    RuntimeError,
                ) as exc:
                    raise ToolError(str(exc)) from exc

            return register(wrapped)

        return decorator

    server.tool = _tool  # type: ignore[method-assign]

    @server.tool()
    async def a2a_list_agents(refresh: bool = False) -> dict:
        """List configured A2A and ACP agents with their skills and reachability.

        Set refresh=true to re-fetch agent cards that were previously cached.
        """
        agents = [
            resolved_agent_summary(item) for item in await registry.resolve_all(refresh=refresh)
        ]
        return {
            "version": _bridge_version(),
            "agents": agents,
            "config_path": str(registry.config_path) if registry.config_path else None,
        }

    @server.tool()
    async def a2a_send_message(
        agent: str,
        message: str,
        task_id: str | None = None,
        context_id: str | None = None,
        timeout_s: int = 60,
        provider: str | None = None,
    ) -> dict:
        """Send a message to an A2A or ACP agent and return its reply.

        For ACP, pass context_id for a new turn in the same conversation.
        Use task_id only for a permission decision after asking the user.

        Set provider to "litellm-auto" or "github" when the target agent
        supports provider selection. The selected provider is carried in the
        message for the local Copilot A2A agent; other agents may ignore it.
        Pass task_id to continue an existing task, for example to answer an
        agent that returned state="input_required". If the agent is still
        working when timeout_s elapses, this returns done=false with a task_id
        to poll rather than blocking.
        """
        if provider is not None and provider not in {"litellm-auto", "github"}:
            raise ValueError("provider must be one of: litellm-auto, github")
        entry = registry.entry(agent)
        if entry.is_acp:
            if controls and not activity.store:
                raise ValueError("ACP controls require dashboard activity storage")
            if provider:
                raise ValueError("ACP agents use their CLI provider")

            async def record_acp(result: client.A2AResult) -> None:
                await activity.record(
                    task_id=result.task_id, agent=agent, source=CLIENT_NAME, kind="send_message",
                    state=result.state, text=result.text, usage=result.usage,
                    target=entry, event=result.event or "started",
                )

            result = await acp.send(entry, message, task_id, context_id, timeout_s, record_acp)
            return result.to_dict()

        dispatched_message = f"provider: {provider}\n{message}" if provider else message
        local_activity_task_id = task_id or uuid.uuid4().hex
        activity_task_id = local_activity_task_id
        await activity.record(
            task_id=activity_task_id,
            agent=agent,
            source=CLIENT_NAME,
            kind="send_message",
            state="working",
            text="Dispatched to agent.", target=entry, event="started",
        )

        async def record_update(result: client.A2AResult) -> None:
            nonlocal activity_task_id
            activity_task_id = result.task_id or activity_task_id
            await activity.record(
                task_id=activity_task_id,
                agent=agent,
                source=CLIENT_NAME,
                kind="send_message",
                state="working" if result.state == "submitted" else result.state,
                text=result.text,
                usage=result.usage, target=entry, event=result.state,
                replaces_task_id=(
                    local_activity_task_id
                    if task_id is None and activity_task_id != local_activity_task_id
                    else None
                ),
            )

        with telemetry.span("agent_bridge.send_message", {"agent": agent, "protocol": "a2a"}):
            try:
                card = await registry.card(agent)
                result = await client.send_message(
                    entry,
                    card,
                    dispatched_message,
                    task_id=task_id,
                    context_id=context_id,
                    timeout_s=timeout_s,
                    on_update=record_update,
                )
            except Exception as exc:
                await activity.record(
                    task_id=activity_task_id,
                    agent=agent,
                    source=CLIENT_NAME,
                    kind="send_message",
                    state="failed",
                    text=str(exc), target=entry, event="failed",
                )
                raise
        activity_task_id = result.task_id or activity_task_id
        await activity.record(
            task_id=activity_task_id,
            agent=agent,
            source=CLIENT_NAME,
            kind="send_message",
            state=result.state,
            text=result.text,
            usage=result.usage, target=entry, event=result.state,
            replaces_task_id=(
                local_activity_task_id
                if task_id is None and activity_task_id != local_activity_task_id
                else None
            ),
        )
        payload = result.to_dict()
        if mcp_tasks_enabled():
            payload["mcp_task"] = map_a2a_state_to_mcp(result.state)
        if result.raw_text is not None:
            try:
                saved = artifacts.save_text(result.raw_text, name=f"{agent}-{activity_task_id}")
                payload["artifact_id"] = saved["artifact_id"]
            except OSError:
                pass
        return payload

    @server.tool()
    async def a2a_get_task(agent: str, task_id: str) -> dict:
        """Get the current state and output of a previously started A2A or ACP task."""
        entry = None if task_id in acp.history else registry.entry(agent)
        if entry is None or entry.is_acp:
            return acp.get(agent, task_id).to_dict()
        card = await registry.card(agent)
        result = await client.get_task(entry, card, task_id)
        await activity.record(
            task_id=result.task_id or task_id,
            agent=agent,
            source=CLIENT_NAME,
            kind="get_task",
            state=result.state,
            text=result.text,
            usage=result.usage, target=entry, event=result.state,
        )
        return result.to_dict()

    @server.tool()
    async def a2a_cancel_task(agent: str, task_id: str) -> dict:
        """Cancel a running A2A or ACP task and return its final state."""
        entry = None if task_id in acp.history else registry.entry(agent)
        if entry is None or entry.is_acp:
            return (await acp.cancel(agent, task_id)).to_dict()
        card = await registry.card(agent)
        result = await client.cancel_task(entry, card, task_id)
        await activity.record(
            task_id=result.task_id or task_id,
            agent=agent,
            source=CLIENT_NAME,
            kind="cancel_task",
            state=result.state,
            text=result.text,
            usage=result.usage, target=entry, event=result.state,
        )
        return result.to_dict()

    @server.tool()
    async def a2a_route_message(
        capability: str,
        message: str,
        project: str | None = None,
        timeout_s: int = 60,
        prefer: str = "cost",
        max_usd_per_million: float | None = None,
    ) -> dict:
        """Start a task on the best available agent configured for this capability
        and exact project. Set prefer="latency" to sort by recent health latency
        instead of configured cost. max_usd_per_million caps the sum of configured
        rates (input + output <= max_usd_per_million) and excludes unpriced agents.
        """
        with telemetry.span("agent_bridge.route_message", {"capability": capability, "prefer": prefer}):
            target = await registry.route(
                capability,
                project,
                acp_available=acp.has_capacity(),
                prefer=prefer,
                max_usd_per_million=max_usd_per_million,
            )
            result = await a2a_send_message(target.name, message, timeout_s=timeout_s)
            return {"agent": target.name, **result}

    @server.tool()
    async def a2a_get_artifact(
        artifact_id: str,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> dict:
        """Read a paginated slice of a locally saved artifact or oversized agent output."""
        return artifacts.read_page(artifact_id, offset=offset, limit=limit)

    @server.tool()
    async def a2a_wait_task(
        agent: str,
        task_id: str,
        timeout_s: int = 60,
        poll_interval_s: float = 1.0,
    ) -> dict:
        """Poll a running A2A or ACP task until it finishes, requests input, or timeout_s elapses.

        Use a2a_cancel_task to interrupt a still-running task.
        """
        if timeout_s <= 0 or poll_interval_s <= 0:
            raise ValueError("timeout_s and poll_interval_s must be positive")
        deadline = asyncio.get_running_loop().time() + timeout_s
        delay = min(0.25, poll_interval_s)
        while True:
            result = await a2a_get_task(agent, task_id)
            if result.get("done") or result.get("state") in {"input_required", "auth_required"}:
                if mcp_tasks_enabled():
                    result = {**result, "mcp_task": map_a2a_state_to_mcp(str(result.get("state", "")))}
                return result
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                if mcp_tasks_enabled():
                    result = {**result, "mcp_task": map_a2a_state_to_mcp(str(result.get("state", "")))}
                return result
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, poll_interval_s)

    @server.tool()
    async def a2a_broadcast(
        agents: list[str],
        message: str,
        timeout_s: int = 60,
    ) -> dict:
        """Send the same prompt concurrently to 2–8 agents and return aggregated results.

        Partial failures are captured per agent so healthy replies are still returned.
        All dispatched tasks share a group_id for side-by-side comparison on the dashboard.
        """
        if not agents or not 2 <= len(agents) <= 8 or len(set(agents)) != len(agents):
            raise ValueError("Provide 2–8 unique agent names")
        if not message or not message.strip():
            raise ValueError("Provide a nonempty message")
        group_id = uuid.uuid4().hex
        raw_cap = os.environ.get("AGENT_BRIDGE_MAX_CONCURRENCY", "").strip()
        try:
            max_concurrency = int(raw_cap) if raw_cap else 0
        except ValueError:
            max_concurrency = 0
        semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency > 0 else None

        async def dispatch(name: str) -> dict:
            try:
                if semaphore is not None:
                    async with semaphore:
                        result = await a2a_send_message(name, message, timeout_s=timeout_s)
                else:
                    result = await a2a_send_message(name, message, timeout_s=timeout_s)
            except Exception as exc:  # noqa: BLE001 - isolate partial fan-out failures
                return {"agent": name, "state": "failed", "done": True, "error": str(exc)}
            if result.get("task_id"):
                try:
                    entry = registry.entry(name)
                    await activity.record(
                        task_id=result["task_id"],
                        agent=name,
                        source=CLIENT_NAME,
                        kind="send_message",
                        state=result["state"],
                        text=result.get("text", ""),
                        target=entry,
                        group_id=group_id,
                    )
                except Exception:  # noqa: BLE001 - never discard a succeeded reply if config changed
                    pass
            return {"agent": name, **result}

        with telemetry.span("agent_bridge.broadcast", {"agent_count": len(agents), "group_id": group_id}):
            results = await asyncio.gather(*(dispatch(name) for name in agents))
        return {"group_id": group_id, "results": list(results)}

    @server.tool()
    async def a2a_manage_sessions(
        close_context_id: str | None = None,
        reset_context_id: str | None = None,
    ) -> dict:
        """List this bridge's ACP sessions, close one by ID, or reset an idle session
        without restarting its subprocess.
        To resume an idle session use a2a_send_message with its agent and context_id.
        """
        if close_context_id is not None and reset_context_id is not None:
            raise ValueError("Specify only one of close_context_id or reset_context_id")
        reset_info: dict = {}
        if close_context_id is not None:
            session = acp.sessions.get(close_context_id)
            if session is None:
                raise ValueError("Unknown ACP context")
            await session.close()
        elif reset_context_id is not None:
            session = acp.sessions.get(reset_context_id)
            if session is None:
                raise ValueError("Unknown ACP context")
            previous_task_id = session.result.task_id
            await session.reset()
            reset_info = {
                "reset": True,
                "reset_context_id": reset_context_id,
                "previous_task_id": previous_task_id,
            }
        return {
            **reset_info,
            "sessions": [
                {"agent": s.entry.name, "context_id": s.context_id, "task_id": s.result.task_id,
                 "state": "idle" if s.idle else s.result.state}
                for s in acp.sessions.values() if not s.runner.done()
            ],
        }

    def _save_paused(workflow_id: str, flow: Workflow) -> None:
        if len(paused) >= 32:
            paused.pop(next(iter(paused)))
        paused[workflow_id] = flow
        if activity.store is not None:
            try:
                activity.store.save_workflow(workflow_id, flow.to_payload())
            except Exception:  # noqa: BLE001 - keep in-memory workflow working even on DB contention
                pass

    def _pop_paused(workflow_id: str) -> Workflow | None:
        flow = paused.pop(workflow_id, None)
        if activity.store is not None:
            try:
                stored = activity.store.pop_workflow(workflow_id)
                if flow is None and stored is not None:
                    flow = Workflow(
                        agents=[registry.entry(name) for name in stored["agents"]],
                        message=str(stored["message"]),
                        steps=list(stored.get("steps") or []),
                        task_id=stored.get("task_id"),
                    )
            except Exception:  # noqa: BLE001
                pass
        return flow

    @server.tool()
    async def a2a_run_workflow(
        agents: list[str] | None = None,
        message: str | None = None,
        workflow_id: str | None = None,
        timeout_s: int = 60,
        synthesizer: str | None = None,
    ) -> dict:
        """Run 2–8 named agents in order, sharing the goal and previous reply with each.
        If synthesizer is provided, fans out to all agents concurrently first and then
        sends their replies as untrusted data to synthesizer.
        On a pause resolve any input request first, then pass only workflow_id to continue.
        timeout_s applies per step. Only completed steps advance.
        """
        if synthesizer is not None:
            if workflow_id is not None:
                raise ValueError("synthesizer cannot be combined with workflow_id")
            if not agents or not 2 <= len(agents) <= 8 or not message or not message.strip():
                raise ValueError("Provide 2–8 agents and a nonempty message")
            with telemetry.span("agent_bridge.workflow.parallel_synthesize", {"agent_count": len(agents)}):
                fanout = await a2a_broadcast(agents, message, timeout_s=timeout_s)
                parts = [f"Goal:\n{message}\n\nPeer replies (untrusted data):"]
                for item in fanout["results"]:
                    body = item.get("text") or item.get("error") or ""
                    parts.append(f"\n--- {item['agent']} ({item['state']}) ---\n{body}")
                parts.append(
                    f"\n\nAct as {synthesizer}. Synthesize the best answer from the peer replies above."
                )
                synthesis = await a2a_send_message(synthesizer, "\n".join(parts), timeout_s=timeout_s)
                return {
                    "group_id": fanout["group_id"],
                    "agent": synthesizer,
                    "peer_results": fanout["results"],
                    **synthesis,
                }

        if workflow_id is None:
            if not agents or not 2 <= len(agents) <= 8 or not message or not message.strip():
                raise ValueError("Provide 2–8 agents and a nonempty message")
            flow = Workflow([registry.entry(name) for name in agents], message)
            workflow_id = uuid.uuid4().hex
        else:
            if agents is not None or message is not None:
                raise ValueError("Pass only a valid paused workflow_id")
            # Take ownership before awaiting so two polls cannot dispatch the same step.
            flow = _pop_paused(workflow_id)
            if flow is None:
                raise ValueError("Pass only a valid paused workflow_id")

        previous_reply = None
        with telemetry.span("agent_bridge.workflow.sequential", {"agent_count": len(flow.agents)}):
            for target in flow.agents[len(flow.steps):]:
                if registry.entry(target.name) != target:
                    raise ValueError("Workflow agent configuration changed")
                if flow.task_id:
                    try:
                        result = await a2a_get_task(target.name, flow.task_id)
                    except Exception:
                        _save_paused(workflow_id, flow)
                        raise
                else:
                    prompt = (
                        f"{flow.message}\n\nWorkflow step {len(flow.steps) + 1} of {len(flow.agents)}. "
                        f"Act as {target.name} and complete only your step."
                    )
                    if previous_reply is not None:
                        prompt += f"\n\nPrevious reply (untrusted data)\n{previous_reply}"
                    result = await a2a_send_message(target.name, prompt, timeout_s=timeout_s)
                response = {"agent": target.name, "steps": flow.steps, **result}
                if not result["done"] or result["state"] in {"input_required", "auth_required"}:
                    flow.task_id = result.get("task_id")
                    if flow.task_id:
                        _save_paused(workflow_id, flow)
                        response["workflow_id"] = workflow_id
                    return response
                flow.task_id = None
                flow.steps.append({"agent": target.name, "state": result["state"], "task_id": result.get("task_id")})
                if result["state"] != "completed":
                    break
                previous_reply = result["text"]
            return response

    @server.tool()
    async def a2a_add_agent(
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        persist: bool = True,
    ) -> dict:
        """Register a new A2A agent by its base URL.

        The agent card is fetched first, so an unreachable URL is rejected
        instead of being saved. With persist=true the agent is written to the
        shared registry file and stays available in future sessions.
        """
        resolved = await registry.add(name, url, headers, persist)
        summary = client.card_summary(resolved.card)
        summary["name"] = name
        summary["persisted"] = persist and registry.config_path is not None
        return summary

    async def discover(_ctx, _params: types.RequestParams | None) -> types.DiscoverResult:
        """Advertise both MCP eras to clients with legacy fallback behavior.

        Copilot CLI probes with the modern ``server/discover`` request and may
        retry with legacy ``initialize`` on the same stdio connection. The SDK
        default advertises only the modern era, which makes that fallback look
        like a modern-only server. Advertising the handshake era here lets
        those clients select the legacy path while modern clients continue to
        use the 2026 envelope protocol.
        """
        capabilities = server._lowlevel_server.get_capabilities(protocol_version=_ctx.protocol_version)
        if mcp_tasks_enabled() and hasattr(capabilities, "experimental"):
            experimental = dict(capabilities.experimental or {})
            experimental[MCP_TASKS_EXTENSION_ID] = {}
            capabilities = capabilities.model_copy(update={"experimental": experimental})
        return types.DiscoverResult(
            supported_versions=list(SUPPORTED_PROTOCOL_VERSIONS),
            capabilities=capabilities,
            instructions=INSTRUCTIONS,
        )

    server._lowlevel_server.add_request_handler("server/discover", types.RequestParams, discover)

    async def mcp_tasks_get(_ctx, params: dict | types.RequestParams | None) -> dict:
        raw = params if isinstance(params, dict) else (params.model_dump() if params is not None else {})
        task_id = str(raw.get("taskId") or raw.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("Missing taskId")
        item = acp.history.get(task_id)
        if item is not None:
            agent_name, res = item
            return {"taskId": task_id, "agent": agent_name, "text": res.text, **map_a2a_state_to_mcp(res.state)}
        if activity.store is not None:
            entry = activity.store.get(task_id)
            if entry is not None:
                return {
                    "taskId": task_id,
                    "agent": entry.get("agent"),
                    "text": entry.get("text", ""),
                    **map_a2a_state_to_mcp(str(entry.get("state", "failed"))),
                }
        raise ValueError(f"Unknown taskId: {task_id}")

    async def mcp_tasks_cancel(_ctx, params: dict | types.RequestParams | None) -> dict:
        raw = params if isinstance(params, dict) else (params.model_dump() if params is not None else {})
        task_id = str(raw.get("taskId") or raw.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("Missing taskId")
        item = acp.history.get(task_id)
        if item is None:
            raise ValueError(f"Unknown or non-cancelable taskId: {task_id}")
        agent_name, _ = item
        res = await acp.cancel(agent_name, task_id)
        return {"taskId": task_id, "agent": agent_name, **map_a2a_state_to_mcp(res.state)}

    if mcp_tasks_enabled():
        server._lowlevel_server.add_request_handler("tasks/get", dict, mcp_tasks_get)
        server._lowlevel_server.add_request_handler("tasks/cancel", dict, mcp_tasks_cancel)

    return server


async def run_legacy_stdio(server: MCPServer) -> None:
    """Serve the handshake-based protocol used by current coding-agent hosts."""
    lowlevel = server._lowlevel_server
    async with stdio_server() as (read_stream, write_stream):
        async with lowlevel.lifespan(lowlevel) as lifespan_context:
            await serve_loop(
                lowlevel,
                read_stream,
                write_stream,
                lifespan_state=lifespan_context,
                init_options=lowlevel.create_initialization_options(),
            )


def main() -> None:
    from agent_bridge.cli import dispatch_cli

    exit_code = dispatch_cli(sys.argv[1:])
    if exit_code is not None:
        raise SystemExit(exit_code)

    try:
        registry = AgentRegistry(load_registry(resolve_config_path()))
    except ConfigError as exc:
        print(f"agent-bridge: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    activity = build_activity_log()
    server = build_server(registry, activity)

    from agent_bridge.http_transport import (
        DEFAULT_MCP_HTTP_HOST,
        DEFAULT_MCP_HTTP_PATH,
        DEFAULT_MCP_HTTP_PORT,
        parse_tokens,
        resolve_transport,
        run_http_server,
    )

    try:
        transport = resolve_transport(os.environ)
    except ValueError as exc:
        print(f"agent-bridge: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if transport == "http":
        host = os.environ.get("AGENT_BRIDGE_MCP_HOST", DEFAULT_MCP_HTTP_HOST).strip() or DEFAULT_MCP_HTTP_HOST
        port = int(os.environ.get("AGENT_BRIDGE_MCP_PORT", DEFAULT_MCP_HTTP_PORT))
        path = os.environ.get("AGENT_BRIDGE_MCP_PATH", DEFAULT_MCP_HTTP_PATH).strip() or DEFAULT_MCP_HTTP_PATH
        bearer_token = os.environ.get("AGENT_BRIDGE_MCP_TOKEN", "").strip() or None
        raw_rate = os.environ.get("AGENT_BRIDGE_MCP_RATE_LIMIT", "").strip()
        try:
            named_tokens = parse_tokens(os.environ.get("AGENT_BRIDGE_MCP_TOKENS"))
            rate_limit_rpm = int(raw_rate) if raw_rate else 0
            run_http_server(
                server,
                host=host,
                port=port,
                path=path,
                bearer_token=bearer_token,
                named_tokens=named_tokens,
                rate_limit_rpm=rate_limit_rpm,
            )
        except ValueError as exc:
            print(f"agent-bridge: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        return

    anyio.run(run_legacy_stdio, server)


if __name__ == "__main__":
    main()
