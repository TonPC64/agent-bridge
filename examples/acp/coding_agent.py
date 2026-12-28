"""Inspect the bridge configuration module with Python's AST after one-time permission."""

import ast
import asyncio
from pathlib import Path
from uuid import uuid4

from acp import run_agent, schema
from echo_agent import EchoAgent


class CodingAgent(EchoAgent):
    async def prompt(self, session_id, prompt, **kwargs):
        source = Path("src/mcp_a2a_bridge/config.py")
        title = f"Read {source} and list its Python definitions"
        call_id = uuid4().hex
        await self.client.session_update(
            session_id=session_id,
            update=schema.AgentPlanUpdate(entries=[
                schema.PlanEntry(content=title, priority="medium", status="pending")
            ]),
        )
        await self.client.session_update(
            session_id=session_id,
            update=schema.ToolCallStart(tool_call_id=call_id, title=title, kind="read", status="pending"),
        )
        decision = await self.client.request_permission(
            session_id=session_id,
            tool_call=schema.ToolCallUpdate(tool_call_id=call_id, title=title, kind="read"),
            options=[
                schema.PermissionOption(option_id="yes", name="Allow once", kind="allow_once"),
                schema.PermissionOption(option_id="no", name="Reject once", kind="reject_once"),
            ],
        )
        status = "failed"
        if getattr(decision.outcome, "option_id", None) != "yes":
            reply = "Inspection declined."
        else:
            try:
                tree = ast.parse(source.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeError):
                reply = "Could not inspect config.py."
            else:
                status = "completed"
                reply = ", ".join(
                    node.name for node in ast.walk(tree)
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                )

        await self.client.session_update(
            session_id=session_id,
            update=schema.ToolCallProgress(tool_call_id=call_id, title=title, status=status),
        )
        await self.say(session_id, "config.py — ")
        await self.say(session_id, reply)
        return schema.PromptResponse(stop_reason="end_turn")


if __name__ == "__main__":
    asyncio.run(run_agent(CodingAgent()))
