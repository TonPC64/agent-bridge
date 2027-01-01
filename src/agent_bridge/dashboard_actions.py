"""Authenticated dashboard operations on the existing registry and transports."""

import asyncio
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from agent_bridge import acp_client, client
from agent_bridge.activity import ActivityLog
from agent_bridge.config import (
    MAX_INSTRUCTIONS_CHARS, ConfigError, edit_config, load_registry,
)
from agent_bridge.registry import AgentDisabledError, AgentRegistry, UnknownAgentError


class AgentForm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128, pattern=r"^[^/\\\x00-\x1f]+$")
    url: str = Field(min_length=1, max_length=2048)
    provider: str | None = None
    project: str | None = None
    capabilities: list[str] = Field(default_factory=list, max_length=64)
    usd_per_million: dict[str, float] | None = None
    cwd: str | None = None
    description: str | None = None
    role_instructions: str | None = Field(None, max_length=MAX_INSTRUCTIONS_CHARS)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    original: str | None = None
    revision: str | None = None
    agent: AgentForm | None


def revision(path: Path) -> str:
    return str(path.stat().st_mtime_ns)


def editable(path: Path, name: str) -> dict:
    try:
        version = revision(path)
        entry = load_registry(path).agents[name]
    except (KeyError, OSError, ConfigError):
        raise HTTPException(409, "Registry changed. Reopen the editor.") from None
    return {
        "revision": version,
        "has_headers": bool(entry.headers),
        "has_file": bool(entry.instructions_file),
        "agent": {key: getattr(entry, key) for key in AgentForm.model_fields},
    }


def _is_absolute_cwd(cwd: str) -> bool:
    if not cwd or any(ord(c) < 32 for c in cwd):
        return False
    if cwd == "~" or cwd.startswith(("~/", "~\\")):
        return True
    return os.path.isabs(cwd)


def change_agent(path: Path, change: Change) -> None:
    old, form = change.original, change.agent
    try:
        with edit_config(path) as agents:
            if old is not None and (old not in agents or revision(path) != change.revision):
                raise HTTPException(409, "Registry changed. Reopen the editor.")
            if form is None:
                if old is None:
                    raise HTTPException(400, "Choose an agent to remove.")
                del agents[old]
                return
            if form.name in (".", ".."):
                raise HTTPException(422, "Choose a different name.")
            if form.name != old and form.name in agents:
                raise HTTPException(409, "An agent already uses this name.")
            spec = agents.get(old, {})
            previous = spec.get("url", "").rstrip("/")
            url = form.url.rstrip("/")
            local = url.startswith("acp://")
            if old is not None and (previous.startswith("acp://") != local or
                                    (url != previous and (spec.get("headers") or previous == "acp://custom"))):
                raise HTTPException(409, "This connection is protected. Change it in the registry file.")
            if local:
                if url not in acp_client.COMMANDS and not (url == previous == "acp://custom"):
                    raise HTTPException(422, "Choose a supported ACP adapter.")
                if not _is_absolute_cwd(form.cwd):
                    raise HTTPException(422, "Enter an absolute working directory or a path starting with ~/.")
            else:
                address = urlsplit(url)
                if (address.scheme not in ("http", "https") or not address.hostname
                        or address.username is not None or address.query or address.fragment
                        or any(ord(c) < 32 or c.isspace() or c in "\\?#" for c in form.url)
                        or form.cwd or form.description or form.role_instructions):
                    raise HTTPException(422, "Use an HTTP(S) base URL without credentials, query or fragment.")
                _ = address.port  # Validate malformed and out-of-range ports.
            if old is not None and old != form.name:
                del agents[old]
            exclude = {"name"} if local else {"name", "cwd", "description", "role_instructions"}
            for field, value in form.model_dump(exclude=exclude).items():
                if value:
                    spec[field] = value
                else:
                    spec.pop(field, None)
            agents[form.name] = spec
    except ConfigError as exc:
        if "trusted registry" in str(exc):
            raise HTTPException(422, "ACP and routing require a trusted AGENT_BRIDGE_CONFIG path.") from None
        raise HTTPException(422, "Check the registry, capabilities and both nonnegative rates.") from None
    except (ValueError, OSError, RuntimeError):
        raise HTTPException(422, "Check the connection, registry path and write permissions.") from None


class Prompt(BaseModel):
    agent: str
    message: str = Field(min_length=1, max_length=20_000)


async def playground(prompt: Prompt, registry: AgentRegistry, log: ActivityLog,
                     acp: acp_client.AcpTasks) -> dict:
    if not prompt.message.strip():
        raise HTTPException(422, "Enter a prompt.")
    try:
        entry = registry.entry(prompt.agent)
    except (UnknownAgentError, AgentDisabledError):
        raise HTTPException(409, "Choose an enabled agent.") from None

    local_id = uuid.uuid4().hex

    async def record(result: client.A2AResult) -> None:
        nonlocal local_id
        if entry.is_acp and result.task_id:
            local_id = result.task_id
        await log.record(
            task_id=local_id, agent=entry.name, kind="playground", source="Playground",
            target=entry, state=result.state, text=result.text, usage=result.usage,
            event=result.event or result.state,
        )

    try:
        if entry.is_acp:
            result = await acp.send(entry, prompt.message, None, None, 60, record)
        else:
            await record(client.A2AResult("working", "Sending prompt…", None, None, False))
            async with asyncio.timeout(90):
                card = await registry.card(entry.name)
                result = await client.send_message(entry, card, prompt.message, on_update=record)
                while not result.done and result.task_id:
                    await asyncio.sleep(2)
                    result = await client.get_task(entry, card, result.task_id)
            await record(result)
    except Exception:
        # Transport errors can include headers or command arguments.
        error = "No reply. Check the agent connection, workspace and sign-in."
        await record(client.A2AResult("failed", error, None, None, True))
        raise HTTPException(502, error) from None
    return {**result.to_dict(), "activity_id": local_id, "usage": result.usage}
