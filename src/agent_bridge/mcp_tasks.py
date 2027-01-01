"""Mapping helpers for the MCP Tasks extension (io.modelcontextprotocol/tasks, SEP-2663)."""

from __future__ import annotations

import os
from collections.abc import Mapping

MCP_TASKS_EXTENSION_ID = "io.modelcontextprotocol/tasks"

# Explicit A2A TaskState -> MCP TaskStatus mapping.
# Note: auth_required is intentionally NOT conflated with input_required so callers
# do not attempt to satisfy an authentication challenge with a plain user message.
A2A_TO_MCP_TASK_STATUS: dict[str, str] = {
    "submitted": "working",
    "working": "working",
    "completed": "completed",
    "failed": "failed",
    "rejected": "failed",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "input_required": "input_required",
    "auth_required": "failed",
}


def mcp_tasks_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("AGENT_BRIDGE_MCP_TASKS", "").strip().lower() in {"1", "true", "yes", "on"}


def map_a2a_state_to_mcp(state: str) -> dict:
    """Translate an A2A task state string into an MCP Tasks status payload."""
    normalized = state.strip().lower()
    mcp_status = A2A_TO_MCP_TASK_STATUS.get(normalized, "failed")
    payload: dict = {"status": mcp_status, "a2a_state": normalized}
    if normalized == "auth_required":
        payload["auth_required"] = True
        payload["status_message"] = "Agent requires authentication; not mapped to input_required."
    elif normalized == "rejected":
        payload["status_message"] = "Agent rejected the task."
    elif normalized not in A2A_TO_MCP_TASK_STATUS:
        payload["status_message"] = f"Unmapped A2A state: {normalized}"
    return payload
