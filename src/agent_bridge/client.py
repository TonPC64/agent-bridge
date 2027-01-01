"""A2A client calls and protobuf-to-plain-data normalization."""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from weakref import WeakKeyDictionary

import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.helpers import new_text_message
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
    Task,
    TaskState,
)
from google.protobuf.json_format import MessageToJson

from agent_bridge.config import AgentEntry
from agent_bridge.usage import token_usage

TERMINAL_STATES = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_REJECTED,
}

BLOCKING_STATES = {
    TaskState.TASK_STATE_INPUT_REQUIRED,
    TaskState.TASK_STATE_AUTH_REQUIRED,
}


def state_name(state: int) -> str:
    return TaskState.Name(state).removeprefix("TASK_STATE_").lower()


def is_done(state: int) -> bool:
    """Stop consuming: the task is finished or is waiting on the caller."""
    return state in TERMINAL_STATES or state in BLOCKING_STATES


def summarize_part(part: Part) -> str:
    # The Part oneof is named "content", not "part".
    which = part.WhichOneof("content")

    if which == "text":
        return part.text

    if which == "raw":
        label = part.filename or "unnamed"
        media = part.media_type or "application/octet-stream"
        return f"[file: {label}, {media}, {len(part.raw)} bytes]"

    if which == "url":
        media = part.media_type or "application/octet-stream"
        return f"[file: {part.url}, {media}]"

    if which == "data":
        return MessageToJson(part.data, indent=0).replace("\n", "")

    return ""


def card_summary(card: AgentCard) -> dict:
    url = None
    if card.supported_interfaces:
        url = card.supported_interfaces[0].url

    return {
        "name": card.name,
        "description": card.description,
        "version": card.version,
        "url": url,
        "streaming": bool(card.capabilities.streaming),
        "input_modes": list(card.default_input_modes),
        "output_modes": list(card.default_output_modes),
        "skills": [
            {
                "id": skill.id,
                "name": skill.name,
                "description": skill.description,
                "tags": list(skill.tags),
                "examples": list(skill.examples),
            }
            for skill in card.skills
        ],
    }


@dataclass
class A2AResult:
    state: str
    text: str
    task_id: str | None
    context_id: str | None
    done: bool
    usage: dict[str, int] | None = None
    event: str | None = None
    raw_text: str | None = None

    def to_dict(self) -> dict:
        result: dict = {"state": self.state, "text": self.text, "done": self.done}
        if self.task_id:
            result["task_id"] = self.task_id
        if self.context_id:
            result["context_id"] = self.context_id
        return result


def _message_text(message: Message) -> str:
    return "\n".join(
        summary for summary in (summarize_part(p) for p in message.parts) if summary
    )


def _reported_usage(payload) -> dict[str, int] | None:
    sources = [payload]
    if hasattr(payload, "status"):
        sources.append(payload.status.message)
    elif hasattr(payload, "artifact"):
        sources.append(payload.artifact)
    if isinstance(payload, Task):
        sources.extend(reversed(payload.artifacts))
    for source in sources:
        metadata = source.metadata
        for key in ("usage", "token_usage", "tokenUsage"):
            if key in metadata and (usage := token_usage(metadata[key])):
                return usage
    return None


DEFAULT_MAX_OUTPUT_CHARS = 200_000


def _resolve_max_output_chars() -> int:
    raw = os.environ.get("AGENT_BRIDGE_MAX_OUTPUT_CHARS", "").strip()
    if not raw:
        return DEFAULT_MAX_OUTPUT_CHARS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_OUTPUT_CHARS
    return max(0, value)


def cap_output(text: str, max_chars: int | None = None) -> str:
    """Truncate oversized agent output with a clear suffix. ``0`` disables capping."""
    limit = _resolve_max_output_chars() if max_chars is None else max_chars
    if limit <= 0 or len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n\n[truncated {omitted} chars; raise AGENT_BRIDGE_MAX_OUTPUT_CHARS to view more]"


def _task_result(task: Task) -> A2AResult:
    text = _message_text(task.status.message) if task.status.HasField("message") else ""
    if not text:
        pieces = []
        for artifact in task.artifacts:
            for part in artifact.parts:
                summary = summarize_part(part)
                if summary:
                    pieces.append(summary)
        text = "\n".join(pieces)

    capped = cap_output(text)
    return A2AResult(
        state=state_name(task.status.state),
        text=capped,
        task_id=task.id or None,
        context_id=task.context_id or None,
        done=is_done(task.status.state),
        usage=_reported_usage(task),
        raw_text=text if capped != text else None,
    )


async def consume_stream(
    chunks: AsyncIterator[StreamResponse],
    task_id: str | None,
    context_id: str | None,
    timeout_s: float = 60,
    on_update: Callable[[A2AResult], Awaitable[None]] | None = None,
    min_update_interval_s: float = 0.25,
) -> A2AResult:
    """Accumulate a StreamResponse iterator into one flat result.

    A terminal status message is the agent's final answer, so it replaces the
    intermediate progress notes rather than being appended to them.

    Returns rather than raises on timeout: a still-running task is a normal
    outcome the caller can poll on.
    """
    pieces: list[str] = []
    cached_text = ""
    pieces_dirty = False
    final_text = ""
    state: int | None = None
    timed_out = False
    usage = None
    last_published_state: int | None = None
    last_published_usage = None
    last_published_at = 0.0
    dirty_update = False

    def current_text() -> str:
        nonlocal cached_text, pieces_dirty
        if final_text:
            return final_text
        if pieces_dirty:
            cached_text = "\n".join(pieces)
            pieces_dirty = False
        return cached_text

    async def publish(*, force: bool = False) -> None:
        nonlocal last_published_state, last_published_usage, last_published_at, dirty_update
        if on_update is None or state is None:
            return
        now = asyncio.get_running_loop().time()
        state_changed = state != last_published_state
        usage_changed = usage != last_published_usage
        terminal = is_done(state)
        if not force and not state_changed and not usage_changed and not terminal:
            if min_update_interval_s > 0 and (now - last_published_at) < min_update_interval_s:
                dirty_update = True
                return
        last_published_state = state
        last_published_usage = usage
        last_published_at = now
        dirty_update = False
        await on_update(
            A2AResult(
                state=state_name(state),
                text=current_text(),
                task_id=task_id,
                context_id=context_id,
                done=terminal,
                usage=usage,
            )
        )

    def record(status) -> None:
        """Route a status message: a terminal one is the answer, others are progress."""
        nonlocal final_text, pieces_dirty
        if not status.HasField("message"):
            return
        text = _message_text(status.message)
        if not text:
            return
        if is_done(status.state):
            final_text = text
        else:
            pieces.append(text)
            pieces_dirty = True

    try:
        async with asyncio.timeout(timeout_s):
            async for chunk in chunks:
                which = chunk.WhichOneof("payload")

                if which == "task":
                    task_id = chunk.task.id or task_id
                    context_id = chunk.task.context_id or context_id
                    state = chunk.task.status.state
                    record(chunk.task.status)

                elif which == "status_update":
                    update = chunk.status_update
                    task_id = update.task_id or task_id
                    context_id = update.context_id or context_id
                    state = update.status.state
                    record(update.status)

                elif which == "artifact_update":
                    update = chunk.artifact_update
                    task_id = update.task_id or task_id
                    context_id = update.context_id or context_id
                    for part in update.artifact.parts:
                        text = summarize_part(part)
                        if text:
                            pieces.append(text)
                            pieces_dirty = True

                elif which == "message":
                    text = _message_text(chunk.message)
                    if text:
                        pieces.append(text)
                        pieces_dirty = True
                    task_id = chunk.message.task_id or task_id
                    context_id = chunk.message.context_id or context_id
                    if state is None:
                        state = TaskState.TASK_STATE_COMPLETED

                if which:
                    # Repeated stream updates are snapshots of the same task.
                    usage = _reported_usage(getattr(chunk, which)) or usage
                await publish()

                if state is not None and is_done(state):
                    break
    except TimeoutError:
        timed_out = True
    finally:
        aclose = getattr(chunks, "aclose", None)
        if aclose is not None:
            await aclose()

    if dirty_update and not timed_out:
        await publish(force=True)

    if timed_out:
        state = TaskState.TASK_STATE_WORKING
    elif state is None:
        state = TaskState.TASK_STATE_COMPLETED

    full_text = current_text()
    capped = cap_output(full_text)
    return A2AResult(
        state=state_name(state),
        text=capped,
        task_id=task_id,
        context_id=context_id,
        done=is_done(state),
        usage=usage,
        raw_text=full_text if capped != full_text else None,
    )


_MAX_HTTP_POOLS_PER_LOOP = 16
_HTTP_POOLS: WeakKeyDictionary[asyncio.AbstractEventLoop, OrderedDict[tuple[tuple[str, str], ...], list]] = WeakKeyDictionary()


def _headers_for(entry: AgentEntry) -> httpx.Headers:
    headers = httpx.Headers(
        {"X-A2A-Source": os.environ.get("AGENT_BRIDGE_CLIENT_NAME", "agent-bridge").strip() or "agent-bridge"}
    )
    headers.update(entry.headers)
    return headers


def _http_client(entry: AgentEntry) -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=_headers_for(entry), timeout=None)


@asynccontextmanager
async def _pooled_http_client(entry: AgentEntry) -> AsyncIterator[httpx.AsyncClient]:
    """Reuse a keep-alive httpx.AsyncClient per event loop and header set."""
    loop = asyncio.get_running_loop()
    headers = _headers_for(entry)
    key = tuple(sorted((k.lower(), v) for k, v in headers.items()))
    pools = _HTTP_POOLS.setdefault(loop, OrderedDict())
    slot = pools.get(key)
    if slot is None or slot[0].is_closed:
        if len(pools) >= _MAX_HTTP_POOLS_PER_LOOP:
            evict_key = next((k for k, v in pools.items() if v[1] == 0), None)
            if evict_key is not None:
                evicted_client, _ = pools.pop(evict_key)
                await evicted_client.aclose()
        http_client = httpx.AsyncClient(
            headers=headers,
            timeout=None,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=32),
        )
        slot = [http_client, 0]
        pools[key] = slot
    else:
        pools.move_to_end(key)
    slot[1] += 1
    try:
        yield slot[0]
    finally:
        slot[1] = max(0, slot[1] - 1)


async def close_http_pools() -> None:
    """Close pooled HTTP clients associated with the current event loop."""
    loop = asyncio.get_running_loop()
    pools = _HTTP_POOLS.pop(loop, None)
    if pools:
        await asyncio.gather(*(slot[0].aclose() for slot in pools.values() if not slot[0].is_closed), return_exceptions=True)


def _build_client(http_client: httpx.AsyncClient, card: AgentCard):
    config = ClientConfig(
        httpx_client=http_client,
        accepted_output_modes=["text/plain"],
    )
    return ClientFactory(config=config).create(card)


async def send_message(
    entry: AgentEntry,
    card: AgentCard,
    message: str,
    task_id: str | None = None,
    context_id: str | None = None,
    timeout_s: int = 60,
    on_update: Callable[[A2AResult], Awaitable[None]] | None = None,
) -> A2AResult:
    async with _pooled_http_client(entry) as http_client:
        client = _build_client(http_client, card)
        request = SendMessageRequest(
            message=new_text_message(
                message,
                role=Role.ROLE_USER,
                task_id=task_id,
                context_id=context_id,
            )
        )
        return await consume_stream(
            client.send_message(request),
            task_id=task_id,
            context_id=context_id,
            timeout_s=timeout_s,
            on_update=on_update,
        )


async def get_task(entry: AgentEntry, card: AgentCard, task_id: str) -> A2AResult:
    async with _pooled_http_client(entry) as http_client:
        client = _build_client(http_client, card)
        task = await client.get_task(GetTaskRequest(id=task_id))
        return _task_result(task)


async def cancel_task(entry: AgentEntry, card: AgentCard, task_id: str) -> A2AResult:
    async with _pooled_http_client(entry) as http_client:
        client = _build_client(http_client, card)
        task = await client.cancel_task(CancelTaskRequest(id=task_id))
        return _task_result(task)
