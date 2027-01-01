import asyncio

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Value

from agent_bridge.client import (
    A2AResult,
    BLOCKING_STATES,
    TERMINAL_STATES,
    _http_client,
    card_summary,
    consume_stream,
    is_done,
    state_name,
    summarize_part,
)
from agent_bridge.config import AgentEntry


async def test_http_client_source_header_and_override(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_CLIENT_NAME", " claude ")
    async with _http_client(AgentEntry(name="a", url="http://example.com")) as client:
        assert client.headers["X-A2A-Source"] == "claude"
    entry = AgentEntry(name="a", url="http://example.com", headers={"x-a2a-source": "override"})
    async with _http_client(entry) as client:
        assert client.headers["X-A2A-Source"] == "override"
    monkeypatch.setenv("AGENT_BRIDGE_CLIENT_NAME", " ")
    async with _http_client(AgentEntry(name="a", url="http://example.com")) as client:
        assert client.headers["X-A2A-Source"] == "agent-bridge"


def test_state_name_strips_prefix_and_lowercases():
    assert state_name(TaskState.TASK_STATE_COMPLETED) == "completed"
    assert state_name(TaskState.TASK_STATE_INPUT_REQUIRED) == "input_required"
    assert state_name(TaskState.TASK_STATE_WORKING) == "working"


def test_terminal_and_blocking_state_membership():
    assert TaskState.TASK_STATE_COMPLETED in TERMINAL_STATES
    assert TaskState.TASK_STATE_FAILED in TERMINAL_STATES
    assert TaskState.TASK_STATE_CANCELED in TERMINAL_STATES
    assert TaskState.TASK_STATE_REJECTED in TERMINAL_STATES
    assert TaskState.TASK_STATE_INPUT_REQUIRED in BLOCKING_STATES
    assert TaskState.TASK_STATE_AUTH_REQUIRED in BLOCKING_STATES
    assert TaskState.TASK_STATE_WORKING not in TERMINAL_STATES
    assert TaskState.TASK_STATE_WORKING not in BLOCKING_STATES


def test_is_done_covers_terminal_and_blocking():
    assert is_done(TaskState.TASK_STATE_COMPLETED) is True
    assert is_done(TaskState.TASK_STATE_INPUT_REQUIRED) is True
    assert is_done(TaskState.TASK_STATE_WORKING) is False


def test_summarize_text_part_returns_text():
    assert summarize_part(Part(text="hello")) == "hello"


def test_summarize_raw_part_never_leaks_bytes():
    part = Part(raw=b"\x89PNG\r\n", media_type="image/png", filename="pic.png")
    assert summarize_part(part) == "[file: pic.png, image/png, 6 bytes]"


def test_summarize_url_part():
    part = Part(url="https://example.com/f.pdf", media_type="application/pdf")
    assert summarize_part(part) == "[file: https://example.com/f.pdf, application/pdf]"


def test_summarize_data_part_inlines_json():
    part = Part(data=ParseDict({"key": "value"}, Value()))
    assert summarize_part(part) == '{"key": "value"}'


def test_summarize_part_returns_empty_string_for_unset_content():
    assert summarize_part(Part()) == ""


def test_card_summary_flattens_useful_fields():
    card = AgentCard(
        name="Planner",
        description="Plans things",
        version="1.2.3",
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version="1.0",
                url="http://localhost:9001/",
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="plan",
                name="Plan",
                description="Make a plan",
                tags=["planning"],
                examples=["plan a trip"],
            )
        ],
    )
    summary = card_summary(card)

    assert summary["name"] == "Planner"
    assert summary["version"] == "1.2.3"
    assert summary["url"] == "http://localhost:9001/"
    assert summary["streaming"] is True
    assert summary["skills"] == [
        {
            "id": "plan",
            "name": "Plan",
            "description": "Make a plan",
            "tags": ["planning"],
            "examples": ["plan a trip"],
        }
    ]


def test_card_summary_handles_card_with_no_interfaces():
    summary = card_summary(AgentCard(name="Bare", description="d", version="1"))
    assert summary["url"] is None
    assert summary["skills"] == []
    assert summary["streaming"] is False


def test_result_to_dict_omits_empty_ids():
    result = A2AResult(
        state="completed", text="hi", task_id=None, context_id=None, done=True
    )
    assert result.to_dict() == {"state": "completed", "text": "hi", "done": True}


def test_result_to_dict_includes_ids_when_present():
    result = A2AResult(
        state="working", text="", task_id="t1", context_id="c1", done=False
    )
    assert result.to_dict() == {
        "state": "working",
        "text": "",
        "done": False,
        "task_id": "t1",
        "context_id": "c1",
    }


# Tests for consume_stream


async def as_stream(items):
    for item in items:
        yield item


def task_chunk(task_id, state):
    return StreamResponse(
        task=Task(id=task_id, context_id="c1", status=TaskStatus(state=state))
    )


def status_chunk(task_id, state, text=None):
    message = None
    if text is not None:
        message = Message(role=Role.ROLE_AGENT, parts=[Part(text=text)])
    return StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id=task_id,
            context_id="c1",
            status=TaskStatus(state=state, message=message),
        )
    )


async def test_consume_stream_final_message_replaces_progress_notes():
    """The terminal message is the answer; working notes are only progress."""
    chunks = as_stream([
        task_chunk("t1", TaskState.TASK_STATE_SUBMITTED),
        status_chunk("t1", TaskState.TASK_STATE_WORKING, "thinking"),
        status_chunk("t1", TaskState.TASK_STATE_COMPLETED, "done"),
    ])
    result = await consume_stream(chunks, task_id=None, context_id=None)

    assert result.state == "completed"
    assert result.text == "done"
    assert result.task_id == "t1"
    assert result.context_id == "c1"
    assert result.done is True


async def test_consume_stream_reports_each_status_before_returning():
    """Removing stream callbacks would hide live progress from the dashboard."""
    updates = []

    async def record(update):
        updates.append(update)
    chunks = as_stream([
        task_chunk("t1", TaskState.TASK_STATE_SUBMITTED),
        status_chunk("t1", TaskState.TASK_STATE_WORKING, "thinking"),
        status_chunk("t1", TaskState.TASK_STATE_COMPLETED, "done"),
    ])

    await consume_stream(
        chunks,
        task_id=None,
        context_id=None,
        on_update=record,
    )

    assert [(update.state, update.text) for update in updates] == [
        ("submitted", ""),
        ("working", "thinking"),
        ("completed", "done"),
    ]


async def test_consume_stream_keeps_progress_when_final_message_is_empty():
    chunks = as_stream([
        task_chunk("t1", TaskState.TASK_STATE_SUBMITTED),
        status_chunk("t1", TaskState.TASK_STATE_WORKING, "partial answer"),
        status_chunk("t1", TaskState.TASK_STATE_COMPLETED),
    ])
    result = await consume_stream(chunks, task_id=None, context_id=None)

    assert result.state == "completed"
    assert result.text == "partial answer"


async def test_consume_stream_stops_at_input_required():
    chunks = as_stream([
        task_chunk("t1", TaskState.TASK_STATE_SUBMITTED),
        status_chunk("t1", TaskState.TASK_STATE_INPUT_REQUIRED, "which city?"),
    ])
    result = await consume_stream(chunks, task_id=None, context_id=None)

    assert result.state == "input_required"
    assert result.text == "which city?"
    assert result.task_id == "t1"
    assert result.done is True


async def test_consume_stream_reports_failed_as_data_not_exception():
    chunks = as_stream([
        task_chunk("t1", TaskState.TASK_STATE_SUBMITTED),
        status_chunk("t1", TaskState.TASK_STATE_FAILED, "upstream exploded"),
    ])
    result = await consume_stream(chunks, task_id=None, context_id=None)

    assert result.state == "failed"
    assert "upstream exploded" in result.text
    assert result.done is True


async def test_consume_stream_handles_direct_message_reply():
    chunks = as_stream([
        StreamResponse(message=Message(role=Role.ROLE_AGENT, parts=[Part(text="hi")]))
    ])
    result = await consume_stream(chunks, task_id=None, context_id=None)

    assert result.text == "hi"
    assert result.state == "completed"
    assert result.done is True


async def test_consume_stream_timeout_returns_working_with_task_id():
    async def slow():
        yield task_chunk("t1", TaskState.TASK_STATE_SUBMITTED)
        await asyncio.sleep(5)
        yield status_chunk("t1", TaskState.TASK_STATE_COMPLETED, "never seen")

    result = await consume_stream(slow(), task_id=None, context_id=None, timeout_s=0.1)

    assert result.state == "working"
    assert result.task_id == "t1"
    assert result.done is False
    assert "never seen" not in result.text


async def test_consume_stream_closes_iterator_on_timeout():
    closed = False

    async def slow():
        nonlocal closed
        try:
            yield task_chunk("t1", TaskState.TASK_STATE_SUBMITTED)
            await asyncio.sleep(5)
            yield status_chunk("t1", TaskState.TASK_STATE_COMPLETED, "never seen")
        finally:
            closed = True

    result = await consume_stream(slow(), task_id=None, context_id=None, timeout_s=0.1)

    assert result.state == "working"
    assert result.task_id == "t1"
    assert closed is True


async def test_consume_stream_preserves_incoming_task_id_when_stream_is_silent():
    chunks = as_stream([
        StreamResponse(message=Message(role=Role.ROLE_AGENT, parts=[Part(text="ok")]))
    ])
    result = await consume_stream(chunks, task_id="given", context_id="ctx")

    assert result.task_id == "given"
    assert result.context_id == "ctx"


async def test_stream_usage_is_a_snapshot_and_survives_an_empty_final_update():
    first = task_chunk("t1", TaskState.TASK_STATE_WORKING)
    first.task.metadata.update({"usage": {"totalTokens": 5}})
    second = status_chunk("t1", TaskState.TASK_STATE_WORKING)
    second.status_update.metadata.update({"usage": {"prompt_tokens": 8, "completion_tokens": 2}})
    final = status_chunk("t1", TaskState.TASK_STATE_COMPLETED, "done")
    final.status_update.status.message.metadata.update({"usage": {"total_tokens": -1, "input_tokens": True}})
    updates = []

    async def record(result):
        updates.append(result.usage)

    result = await consume_stream(as_stream([first, second, final]), None, None, on_update=record)
    counts = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
    assert updates == [{"total_tokens": 5}, counts, counts]
    assert result.usage == counts
    assert "usage" not in result.to_dict()


async def test_direct_message_accepts_only_valid_reported_counts():
    message = Message(metadata={"usage": {
        "input_tokens": 1.5, "output_tokens": "5", "total_tokens": 0, "unrelated": "omit"
    }})
    result = await consume_stream(as_stream([StreamResponse(message=message)]), None, None)
    assert result.usage == {"total_tokens": 0}


async def test_pooled_http_client_reuses_and_closes_cleanly():
    from agent_bridge.client import _pooled_http_client, close_http_pools

    entry = AgentEntry(name="a", url="http://example.com", headers={"X-Test": "1"})
    async with _pooled_http_client(entry) as c1:
        pass
    async with _pooled_http_client(entry) as c2:
        pass
    assert c1 is c2
    await close_http_pools()
    assert c1.is_closed
    async with _pooled_http_client(entry) as c3:
        pass
    assert c3 is not c1
    await close_http_pools()


async def test_consume_stream_throttles_working_updates_and_flushes_terminal():
    chunks = [status_chunk("t-throttle", TaskState.TASK_STATE_WORKING, f"chunk-{i}") for i in range(5)]
    chunks.append(status_chunk("t-throttle", TaskState.TASK_STATE_COMPLETED, "final-answer"))
    updates = []

    async def on_update(res):
        updates.append((res.state, res.text))

    result = await consume_stream(
        as_stream(chunks),
        task_id="t-throttle",
        context_id=None,
        on_update=on_update,
        min_update_interval_s=10.0,
    )
    assert result.state == "completed"
    assert result.text == "final-answer"
    assert len(updates) == 2
    assert updates[0][0] == "working"
    assert updates[1] == ("completed", "final-answer")


def test_cap_output_truncates_and_respects_zero(monkeypatch):
    from agent_bridge.client import cap_output

    monkeypatch.setenv("AGENT_BRIDGE_MAX_OUTPUT_CHARS", "10")
    capped = cap_output("0123456789abcdef")
    assert capped.startswith("0123456789\n\n[truncated 6 chars;")
    monkeypatch.setenv("AGENT_BRIDGE_MAX_OUTPUT_CHARS", "0")
    assert cap_output("0123456789abcdef") == "0123456789abcdef"
