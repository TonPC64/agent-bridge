"""Local Agent Client Protocol turns. The ACP SDK is optional for A2A-only hosts."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path

from a2a.types import AgentCard, AgentSkill

from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.client import A2AResult
from agent_bridge.config import MAX_INSTRUCTIONS_CHARS, AgentEntry, read_instructions
from agent_bridge.permissions import DEFAULT_READ_GRANT_TTL_S, SessionPermissionStore, is_safe_read_only
from agent_bridge.redaction import redact_secrets
from agent_bridge.usage import token_usage

COMMANDS = {
    "acp://codex": ("codex-acp",),
    "acp://claude": ("claude-agent-acp",),
    "acp://copilot": ("copilot", "--acp"),
    "acp://agy": ("agy", "acp", "--disable-telemetry"),
}


def _command(entry: AgentEntry) -> tuple[str, ...]:
    command = entry.command if entry.url == "acp://custom" else COMMANDS.get(entry.url)
    if not command:
        raise ValueError(f"Expected one of {[*COMMANDS, 'acp://custom']}")
    if find_spec("acp") is None:
        raise RuntimeError("Install agent-bridge-mcp[acp] to use local agents")
    if not entry.cwd or not Path(entry.cwd).expanduser().is_dir():
        raise ValueError("ACP working directory is missing")
    name, *args = command
    if entry.url == "acp://custom":
        if not Path(name).is_absolute() or not shutil.which(name):
            raise RuntimeError("Custom ACP executable missing or not executable")
        return command
    executable = shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local/bin"))
    if not executable or not Path(executable).is_absolute():
        raise RuntimeError(f"Cannot find {name} on PATH")
    return executable, *args


def local_card(entry: AgentEntry) -> AgentCard:
    _command(entry)
    return AgentCard(
        name=entry.name,
        description=entry.description or (
            "Custom local ACP agent" if entry.url == "acp://custom"
            else f"Local {COMMANDS[entry.url][0]} coding agent via ACP"
        ),
        version="1",
        capabilities={"streaming": True},
        skills=[
            AgentSkill(id=role, name=role, description=entry.description or role, tags=[role])
            for role in dict.fromkeys(entry.capabilities)
        ],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
    )


IDLE_SECONDS = 600
MAX_SESSIONS = 8
MAX_STDERR_TAIL_BYTES = 2048
MAX_STDERR_PREVIEW_CHARS = 240


def format_stderr_tail(data: bytes) -> str:
    """Decode, redact, collapse whitespace, and truncate captured ACP stderr."""
    text = data.decode("utf-8", errors="replace")
    text = redact_secrets(" ".join(text.split()))
    if len(text) > MAX_STDERR_PREVIEW_CHARS:
        text = text[-MAX_STDERR_PREVIEW_CHARS:]
    return text


def _first_prompt(entry: AgentEntry, message: str) -> str:
    role = entry.role_instructions
    if not role:
        if not entry.instructions_file:
            return message
        try:
            role = read_instructions(Path(entry.instructions_file).expanduser())
        except (OSError, UnicodeError) as exc:
            raise ValueError(f'Cannot read ACP instructions_file for "{entry.name}"') from exc
    if not role.strip() or len(role) > MAX_INSTRUCTIONS_CHARS:
        raise ValueError(f'ACP instructions_file must contain 1 to {MAX_INSTRUCTIONS_CHARS} characters')
    return f"Role instructions:\n{role.strip()}\n\nTask:\n{message}"


class Session:
    def __init__(self, entry: AgentEntry, on_update: Callable[[A2AResult], Awaitable[None]]):
        self.entry = entry
        self.command = _command(entry)
        self.cwd = str(Path(entry.cwd).expanduser())
        self.on_update = on_update
        self.context_id = uuid.uuid4().hex
        self.ready = asyncio.Event()
        self.pending = asyncio.Event()
        self.permission: asyncio.Future[str] | None = None
        self.permission_title = ""
        self.permission_kind: str | None = None
        self._stderr_tail = bytearray()
        self.grants = SessionPermissionStore()
        self.dashboard_controls = False
        self.connection = None
        self._conn = None
        self.session_id = None
        self.idle = False
        self.runner: asyncio.Task
        self.result: A2AResult

    def start(self, message: str) -> None:
        self.request_id = uuid.uuid4().hex
        self.idle = False
        self.message = message
        self._reply_chunks: list[str] = []
        self.last_preview = 0.0
        self.result = A2AResult("working", "Starting turn…", uuid.uuid4().hex, self.context_id, False)
        self.ready.clear()
        self.pending.set()

    async def reset(self) -> None:
        """Start a fresh ACP session on the already-running subprocess without restarting it."""
        if not self.idle or self._conn is None:
            raise ValueError("Can only reset an idle ACP session")
        fresh = await self._conn.new_session(cwd=self.cwd, mcp_servers=list(self.entry.mcp_servers))
        self.session_id = fresh.session_id
        self._reply_chunks = []
        self.grants.revoke_all()
        self.request_id = uuid.uuid4().hex
        self.result = A2AResult("completed", "Session reset", uuid.uuid4().hex, self.context_id, True)

    def _reply_text(self) -> str:
        if len(self._reply_chunks) > 1:
            self._reply_chunks = ["".join(self._reply_chunks)]
        return self._reply_chunks[0] if self._reply_chunks else ""

    async def publish(self, state: str, text: str, event: str | None = None) -> None:
        if self.result.state != state or state == "input_required":
            self.request_id = uuid.uuid4().hex
        self.result.event = event or state
        self.result.state = state
        self.result.text = text
        self.result.done = state != "working"
        await self.on_update(self.result)
        if self.result.done:
            self.ready.set()

    async def session_update(self, session_id, update, **kwargs):
        if self.connection is None or session_id != self.session_id:
            return
        kind = update.session_update
        if kind == "agent_message_chunk" and update.content.type == "text":
            self._reply_chunks.append(update.content.text)
            now = time.monotonic()
            if now - self.last_preview < 0.25:
                return
            self.last_preview = now
            text = self._reply_text()
        elif kind in {"tool_call", "tool_call_update"}:
            text = f"{update.title or 'Tool'} ({update.status or 'pending'})"
        elif kind == "plan":
            text = "\n".join(f"{e.status}: {e.content}" for e in update.entries)
        elif kind == "token_usage":
            counts = token_usage(update.usage.model_dump())
            if not counts:
                return
            # Each update covers distinct calls. Keep only splits present on every call.
            if self.result.usage:
                counts = token_usage({k: v + self.result.usage[k] for k, v in counts.items() if k in self.result.usage})
            self.result.usage = counts
            text = self.result.text
        else:
            return
        if self.permission is None:
            await self.publish("working", text, kind)

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        from acp import schema

        outcome = schema.DeniedOutcome()
        allow_option = next((o for o in options if o.kind == "allow_once"), None)
        kind = getattr(tool_call, "kind", None)
        if (self.connection is not None and session_id == self.session_id
                and self.permission is None and tool_call.title and allow_option):
            if self.grants.is_allowed(tool_call.title, self.entry.permission_allowlist, kind=kind):
                await self.publish("working", f"Auto-approved read-only action: {tool_call.title}", "permission")
                return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(option_id=allow_option.option_id))
            self.permission_title = tool_call.title
            self.permission_kind = kind
            self.permission = asyncio.get_running_loop().create_future()
            try:
                hint = ("Review on the authenticated dashboard." if self.dashboard_controls
                        else "Ask the user. Reply allow_once, allow_read_10m (read-only), or reject_once.")
                await self.publish("input_required", f"{tool_call.title}\n{hint}")
                decision = await self.permission
                option = next((o for o in options if o.kind == decision), None)
                if option:
                    outcome = schema.AllowedOutcome(option_id=option.option_id)
            finally:
                self.permission = None
                self.permission_kind = None
        return schema.RequestPermissionResponse(outcome=outcome)

    async def _drain_stderr(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(512)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > MAX_STDERR_TAIL_BYTES:
                    del self._stderr_tail[:-MAX_STDERR_TAIL_BYTES]
        except Exception:
            pass

    async def run(self) -> None:
        stderr_task: asyncio.Task | None = None
        try:
            from acp import schema, spawn_agent_process

            async with spawn_agent_process(
                self, *self.command, cwd=self.cwd,
                transport_kwargs={"stderr": asyncio.subprocess.PIPE, "limit": 4 * 1024 * 1024},
            ) as (conn, proc):
                self._conn = conn
                stderr_task = asyncio.create_task(self._drain_stderr(getattr(proc, "stderr", None)))
                async with asyncio.timeout(60):
                    init = await conn.initialize(
                        protocol_version=1,
                        client_capabilities=schema.ClientCapabilities(
                            session=schema.ClientSessionCapabilities(token_usage=schema.TokenUsageCapabilities())
                        ),
                    )
                    if init.protocol_version != 1:
                        raise ValueError("Unsupported ACP version")
                    session = await conn.new_session(cwd=self.cwd, mcp_servers=list(self.entry.mcp_servers))
                    self.session_id = session.session_id

                while True:
                    self.pending.clear()
                    self.connection = conn
                    try:
                        async with asyncio.timeout(1800):
                            response = await conn.prompt(
                                session_id=self.session_id,
                                prompt=[schema.TextContentBlock(type="text", text=self.message)],
                            )
                    finally:
                        self.connection = None
                    reason = response.stop_reason
                    if reason != "end_turn":
                        state = {"cancelled": "canceled", "refusal": "rejected"}.get(reason, "failed")
                        await self.publish(state, f"{reason}\n{self._reply_text()}".strip())
                        return
                    self.idle = True
                    await self.publish("completed", self._reply_text())
                    try:
                        async with asyncio.timeout(IDLE_SECONDS):
                            await self.pending.wait()
                    except TimeoutError:
                        return
                    finally:
                        self.idle = False
        except asyncio.CancelledError:
            if not self.result.done or self.result.state == "input_required":
                await self.publish("canceled", "Canceled")
        except TimeoutError:
            await self.publish("failed", "ACP turn timed out")
        except Exception as exc:
            # SDK errors can include private command arguments; only include redacted stderr tail.
            if stderr_task is not None and not stderr_task.done():
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(asyncio.shield(stderr_task), 0.1)
            detail = format_stderr_tail(bytes(self._stderr_tail))
            suffix = f" Details: {detail}" if detail else ""
            await self.publish("failed", f"ACP error ({type(exc).__name__}). Check CLI login and workspace.{suffix}")
        finally:
            self._conn = None
            if stderr_task is not None:
                stderr_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await stderr_task

    async def close(self) -> None:
        self.idle = False
        if self.connection:
            try:
                await asyncio.wait_for(self.connection.cancel(session_id=self.session_id), 1)
            except Exception:
                pass  # Close the subprocess even if the agent stopped responding.
        self.runner.cancel()
        await asyncio.gather(self.runner, return_exceptions=True)
        if not self.result.done or self.result.state == "input_required":
            await self.publish("canceled", "Canceled")


class AcpTasks:
    """Each MCP server owns its sessions and a bounded history of turn results."""

    def __init__(
        self,
        store: SQLiteActivityStore | None = None,
        metadata_store: SQLiteActivityStore | None = None,
    ):
        self.store = store
        self.metadata_store = metadata_store or store
        self.monitors: set[asyncio.Task] = set()
        self.history: dict[str, tuple[str, A2AResult]] = {}
        self.sessions: dict[str, Session] = {}

    def has_capacity(self) -> bool:
        return len(self.sessions) < MAX_SESSIONS or any(s.idle for s in self.sessions.values())

    async def monitor(self, session: Session) -> None:
        controls_store = self.store
        meta_store = self.metadata_store
        assert meta_store is not None
        previous = None
        refresh = 0
        try:
            while not session.runner.done():
                request_id = session.request_id
                with suppress(sqlite3.Error):
                    if request_id != previous or time.monotonic() >= refresh:
                        result = session.result
                        state = "idle" if session.idle else result.state
                        if controls_store is not None:
                            controls_store.heartbeat(
                                session.context_id, request_id, session.entry.name, result.task_id,
                                state,
                                session.permission_title if result.state == "input_required" else "",
                            )
                        meta_store.save_session(
                            context_id=session.context_id,
                            agent=session.entry.name,
                            cwd=session.cwd,
                            last_state=state,
                            last_task_id=result.task_id,
                            summary=result.text[:240],
                            live=True,
                        )
                        previous, refresh = request_id, time.monotonic() + 5
                    decision = controls_store.decision(request_id) if controls_store is not None else None
                    if decision == "close":
                        await session.close()
                        return
                    if decision == "revoke_grants":
                        session.grants.revoke_all()
                        if session.permission and not session.permission.done() and session.result.state == "input_required":
                            await session.publish("input_required", session.result.text, "permission")
                        else:
                            await session.publish("completed" if session.idle else "working", "Revoked active session grants", "permission")
                        previous = None
                    elif (decision in {"allow_once", "allow_read_10m", "reject_once"} and session.permission
                            and not session.permission.done() and session.result.state == "input_required"):
                        resolved = decision
                        label = decision
                        if decision == "allow_read_10m":
                            if is_safe_read_only(session.permission_title, kind=session.permission_kind):
                                session.grants.grant_read_only(DEFAULT_READ_GRANT_TTL_S)
                                resolved = "allow_once"
                            else:
                                resolved = "reject_once"
                                label = f"{decision} (rejected: not read-only)"
                        session.ready.clear()
                        session.permission.set_result(resolved)
                        await session.publish("working", f"Dashboard decision: {label}", "permission")
                await asyncio.sleep(0.5)
        finally:
            with suppress(sqlite3.Error):
                if controls_store is not None:
                    controls_store.drop_control(session.context_id)
                meta_store.mark_session_closed(session.context_id, session.result.state)

    def get(self, agent: str, task_id: str) -> A2AResult:
        item = self.history.get(task_id)
        if item and item[0] == agent:
            return item[1]
        if self.metadata_store is not None:
            with suppress(sqlite3.Error):
                row = self.metadata_store.get_acp_task(agent, task_id)
                if row is not None:
                    return A2AResult(
                        state=row["state"],
                        text=row["text"],
                        task_id=row["task_id"],
                        context_id=row["context_id"],
                        done=row["done"],
                        usage=row["usage"],
                    )
        raise ValueError("Unknown ACP task")

    def _persist_result(self, agent: str, result: A2AResult) -> None:
        if self.metadata_store is None or not result.task_id:
            return
        with suppress(sqlite3.Error):
            self.metadata_store.save_acp_task(
                task_id=result.task_id,
                agent=agent,
                state=result.state,
                text=result.text,
                context_id=result.context_id,
                done=result.done,
                usage=result.usage,
            )

    async def cancel(self, agent: str, task_id: str) -> A2AResult:
        result = self.get(agent, task_id)
        session = self.sessions.get(result.context_id)
        if session and session.result is result and result.state in {"working", "input_required"}:
            await session.close()
        self._persist_result(agent, result)
        return result

    async def close(self):
        await asyncio.gather(*(s.close() for s in self.sessions.values()))
        await asyncio.gather(*self.monitors, return_exceptions=True)

    async def send(
        self, entry: AgentEntry, message: str, task_id: str | None, context_id: str | None,
        timeout_s: int, on_update: Callable[[A2AResult], Awaitable[None]],
    ) -> A2AResult:
        if task_id:
            if self.store:
                raise ValueError("Review ACP permissions on the authenticated dashboard")
            result = self.get(entry.name, task_id)
            session = self.sessions.get(result.context_id)
            if not session or session.entry != entry or (context_id and context_id != result.context_id):
                raise ValueError("ACP session mismatch")
            if (session.result is not result or not session.permission or session.permission.done()
                    or message not in {"allow_once", "allow_read_10m", "reject_once"}):
                raise ValueError("Use task_id only for a pending allow_once, allow_read_10m, or reject_once decision")
            resolved = message
            if message == "allow_read_10m":
                if not is_safe_read_only(session.permission_title, kind=session.permission_kind):
                    raise ValueError("allow_read_10m is only allowed for safe read-only actions")
                session.grants.grant_read_only(DEFAULT_READ_GRANT_TTL_S)
                resolved = "allow_once"
            session.ready.clear()
            session.permission.set_result(resolved)
            await session.publish("working", f"Permission decision: {message}", "permission")
        else:
            if context_id:
                session = self.sessions.get(context_id)
                if not session or session.entry != entry or not session.idle:
                    raise ValueError("Unknown or busy ACP context")
                session.start(message)
            else:
                message = _first_prompt(entry, message)
                session = Session(entry, on_update)
                while len(self.sessions) >= MAX_SESSIONS:
                    idle = next((s for s in self.sessions.values() if s.idle), None)
                    if not idle:
                        raise ValueError("Too many active ACP sessions")
                    await idle.close()
                session.start(message)
                self.sessions[session.context_id] = session
                session.dashboard_controls = self.store is not None
                session.runner = asyncio.create_task(session.run())
                if self.metadata_store:
                    monitor = asyncio.create_task(self.monitor(session))
                    self.monitors.add(monitor)
                    monitor.add_done_callback(self.monitors.discard)
                session.runner.add_done_callback(lambda _: self.sessions.pop(session.context_id, None))
            result = session.result
            if len(self.history) >= 100:
                oldest = next(
                    (key for key, (_, r) in self.history.items() if r.done and r.state != "input_required"),
                    None,
                )
                if oldest is not None:
                    del self.history[oldest]
            self.history[result.task_id] = (entry.name, result)
            await on_update(result)
        try:
            await asyncio.wait_for(session.ready.wait(), timeout_s)
        except asyncio.CancelledError:
            if session.result is result:
                await session.close()
            raise
        except TimeoutError:
            pass  # The MCP caller can poll while this turn continues.
        self._persist_result(entry.name, result)
        return result
