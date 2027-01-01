"""Resolve and cache A2A agent cards."""

from __future__ import annotations

import asyncio
import ipaddress
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from queue import Queue
from typing import Any
from urllib.parse import urlsplit

import httpx
from a2a.client import A2ACardResolver
from a2a.types import AgentCard

from agent_bridge import acp_client, client
from agent_bridge.config import (
    MAX_INSTRUCTIONS_CHARS, AgentEntry, Registry, load_registry, read_instructions, save_agent,
)
from agent_bridge.snapshots import SnapshotSubscribers

CARD_FETCH_TIMEOUT_S = 30.0


class UnknownAgentError(Exception):
    """No agent with that name is configured."""


class AgentDisabledError(Exception):
    pass


class AgentUnreachableError(Exception):
    """The agent is configured but its card could not be fetched."""


@dataclass
class ResolvedAgent:
    entry: AgentEntry
    card: AgentCard | None
    error: str | None
    health: dict | None = None

    @property
    def reachable(self) -> bool:
        return self.card is not None


def resolved_agent_summary(item: ResolvedAgent) -> dict:
    summary = {
        "name": item.entry.name,
        "configured_url": item.entry.url,
        "reachable": item.reachable,
        "enabled": item.entry.enabled,
    }
    if item.health:
        summary["health"] = item.health
    if item.entry.is_acp:
        summary["protocol"] = "acp"
    if item.entry.project:
        summary["project"] = item.entry.project
    if item.entry.capabilities:
        summary["capabilities"] = list(item.entry.capabilities)
    if item.entry.usd_per_million:
        summary["usd_per_million"] = dict(item.entry.usd_per_million)
    if item.entry.provider:
        summary["provider"] = item.entry.provider
    if item.card is not None:
        summary.update(client.card_summary(item.card))
        summary["name"] = item.entry.name
    elif item.error:
        summary["error"] = item.error
    instructions = (
        {"path": "Dashboard role", "text": item.entry.role_instructions}
        if item.entry.role_instructions else _read_instructions(item.entry.instructions_file)
    )
    if instructions is not None:
        summary["instructions"] = instructions
    return summary


def _read_instructions(path: str | None) -> dict | None:
    if not path:
        return None
    file = Path(path).expanduser()
    try:
        text = read_instructions(file)
    except (OSError, UnicodeError) as exc:
        return {"path": str(file), "error": str(exc)}
    return {"path": str(file), "text": text[:MAX_INSTRUCTIONS_CHARS], "truncated": len(text) > MAX_INSTRUCTIONS_CHARS}


_BLOCKED_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
})


def validate_agent_url(url: str) -> None:
    """Reject non-HTTP(S) schemes and cloud metadata / link-local endpoints."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Agent URL must be an http:// or https:// URL with a hostname")
    host = parsed.hostname.strip().lower().strip("[]")
    if host in _BLOCKED_METADATA_HOSTS:
        raise ValueError(f"Agent URL host {host!r} is not allowed")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        raise ValueError(f"Agent URL address {host!r} is not allowed")


async def fetch_card_over_http(entry: AgentEntry) -> AgentCard:
    async with httpx.AsyncClient(
        headers=entry.headers, timeout=CARD_FETCH_TIMEOUT_S
    ) as http_client:
        resolver = A2ACardResolver(httpx_client=http_client, base_url=entry.url)
        return await resolver.get_agent_card()


class AgentRegistry:
    def __init__(
        self,
        registry: Registry,
        fetch_card: Callable[[AgentEntry], Awaitable[AgentCard]] | None = None,
    ) -> None:
        self._registry = registry
        self._fetch_card = fetch_card or fetch_card_over_http
        self._cards: dict[str, AgentCard] = {}
        self._health: dict[str, dict] = {}
        self._inflight: dict[tuple[int, str], asyncio.Task[AgentCard]] = {}
        self._lock = threading.RLock()
        self._subscribers = SnapshotSubscribers()
        self._summaries: dict[str, dict] = {}
        self._mtime_ns: int | None = None

    @property
    def config_path(self) -> Path | None:
        return self._registry.path

    def names(self) -> list[str]:
        with self._lock:
            return list(self._registry.agents)

    def http_aliases(self) -> dict[str, str]:
        with self._lock:
            return {e.url: e.name for e in self._registry.agents.values() if not e.is_acp}

    def refresh_from_disk(self) -> None:
        """Pick up edits to the registry file (e.g. an agent toggled on the dashboard)."""
        path = self._registry.path
        if path is None or not path.is_file():
            return
        mtime = path.stat().st_mtime_ns
        if mtime != self._mtime_ns:
            self.reload(load_registry(path))
            self._mtime_ns = mtime

    def entry(self, name: str) -> AgentEntry:
        self.refresh_from_disk()
        with self._lock:
            try:
                found = self._registry.agents[name]
                if not found.enabled:
                    raise AgentDisabledError(f'Agent "{name}" is disabled. Enable it on the dashboard.')
                return found
            except KeyError:
                known = ", ".join(sorted(self._registry.agents)) or "(none configured)"
                raise UnknownAgentError(
                    f'Unknown agent "{name}". Configured agents: {known}'
                ) from None

    async def card(self, name: str) -> AgentCard:
        entry = self.entry(name)
        with self._lock:
            cached = self._cards.get(name)
        if cached is not None:
            return cached

        key = (id(asyncio.get_running_loop()), name)
        with self._lock:
            task = self._inflight.get(key)
            owner = task is None
            if owner:
                task = asyncio.create_task(self._fetch_one(entry))
                self._inflight[key] = task

        try:
            card = await asyncio.shield(task)
        finally:
            if owner:
                with self._lock:
                    if self._inflight.get(key) is task:
                        self._inflight.pop(key, None)

        with self._lock:
            if self._registry.agents.get(name) != entry:
                raise AgentUnreachableError("Agent changed during lookup")
            self._cards[name] = card
        return card

    async def _fetch_one(self, entry: AgentEntry) -> AgentCard:
        try:
            if entry.is_acp:
                return acp_client.local_card(entry)
            return await self._fetch_card(entry)
        except Exception as exc:
            cause = type(exc).__name__ if entry.headers else str(exc)
            raise AgentUnreachableError(
                f'Could not fetch the agent card for "{entry.name}" '
                f"at {entry.url}: {cause}"
            ) from exc

    async def resolve_all(self, refresh: bool = False) -> list[ResolvedAgent]:
        self.refresh_from_disk()
        if refresh:
            self.clear_cache()

        while True:
            with self._lock:
                entries = list(self._registry.agents.values())
            resolved = await asyncio.gather(*(self._resolve_one(e) for e in entries))
            summaries = [resolved_agent_summary(item) for item in resolved]
            with self._lock:
                if entries == list(self._registry.agents.values()):
                    self._summaries = {summary["name"]: summary for summary in summaries}
                    break
        self._subscribers.publish({"agents": summaries})
        return resolved

    async def _resolve_one(self, entry: AgentEntry) -> ResolvedAgent:
        if not entry.enabled:
            return ResolvedAgent(entry=entry, card=None, error=None)
        with self._lock:
            cached = self._cards.get(entry.name)
        if cached is not None:
            return ResolvedAgent(entry, cached, None, self._health.get(entry.name))
        start = time.perf_counter()
        error = None
        try:
            card = await self._fetch_one(entry)
        except AgentUnreachableError as exc:
            card, error = None, str(exc)
        health = {"checked_at": time.time(), "latency_ms": round((time.perf_counter() - start) * 1000, 1)}
        with self._lock:
            if card and self._registry.agents.get(entry.name) == entry:
                self._cards[entry.name] = card
                self._health[entry.name] = health
        return ResolvedAgent(entry, card, error, health)

    async def route(
        self,
        capability: str,
        project: str | None,
        *,
        acp_available: bool,
        prefer: str = "cost",
        max_usd_per_million: float | None = None,
    ) -> AgentEntry:
        """Only explicitly opted-in agents may receive an automatically routed prompt."""
        if prefer not in {"cost", "latency"}:
            raise ValueError("prefer must be 'cost' or 'latency'")
        if max_usd_per_million is not None and max_usd_per_million < 0:
            raise ValueError("max_usd_per_million must be nonnegative")
        self.refresh_from_disk()
        with self._lock:
            health_snapshot = dict(self._health)
            entries = [
                e for e in self._registry.agents.values()
                if e.enabled and capability in e.capabilities and e.project == project
                and (not e.is_acp or acp_available)
                and (
                    max_usd_per_million is None
                    or (e.usd_per_million is not None and sum(e.usd_per_million.values()) <= max_usd_per_million)
                )
            ]

        def _cost(e: AgentEntry) -> float:
            return sum(e.usd_per_million.values()) if e.usd_per_million else float("inf")

        def _latency(e: AgentEntry) -> float:
            info = health_snapshot.get(e.name)
            val = info.get("latency_ms") if isinstance(info, dict) else None
            return float(val) if isinstance(val, (int, float)) else float("inf")

        if prefer == "latency":
            entries.sort(key=lambda e: (_latency(e), _cost(e), e.name))
        else:
            # Equal input/output weights provide a stable estimate before the prompt runs.
            entries.sort(key=lambda e: (_cost(e), e.name))
        for entry in entries:
            try:
                card = await self._fetch_one(entry)
            except AgentUnreachableError:
                continue
            with self._lock:
                if self.entry(entry.name) == entry:
                    self._cards[entry.name] = card
                    return entry
        raise ValueError("No available agent for that capability and project")

    async def add(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None,
        persist: bool,
    ) -> ResolvedAgent:
        self.refresh_from_disk()
        entry = AgentEntry(name=name, url=url.rstrip("/"), headers=headers or {})
        with self._lock:
            previous = self._registry.agents.get(name)
            if previous and (previous.capabilities or previous.is_acp):
                raise ValueError("Cannot replace a trusted agent through MCP")
        if entry.is_acp:
            raise ValueError("Configure local ACP agents in the trusted registry file")
        validate_agent_url(entry.url)
        card = await self._fetch_one(entry)

        if persist and self._registry.path is not None:
            save_agent(self._registry.path, entry)

        with self._lock:
            self._registry.agents[name] = entry
            self._cards[name] = card
        resolved = ResolvedAgent(entry=entry, card=card, error=None)
        summary = resolved_agent_summary(resolved)
        with self._lock:
            self._summaries[name] = summary
            snapshot = {
                "agents": [
                    self._summaries[configured.name]
                    for configured in self._registry.agents.values()
                    if configured.name in self._summaries
                ]
            }
        self._subscribers.publish(snapshot)
        return resolved

    def reload(self, new_registry: Registry) -> bool:
        """Replace the configured agents when the registry file changes."""
        with self._lock:
            if new_registry.agents == self._registry.agents:
                return False
            previous = self._registry.agents
            self._registry = new_registry
            for name, card_entry in list(self._cards.items()):
                del card_entry
                if previous.get(name) != new_registry.agents.get(name):
                    self._cards.pop(name, None)
                    self._health.pop(name, None)
                    self._summaries.pop(name, None)
            for name in list(self._summaries):
                if name not in new_registry.agents:
                    self._summaries.pop(name, None)
            return True

    def clear_cache(self) -> None:
        with self._lock:
            self._cards.clear()
            self._health.clear()

    def subscribe(self) -> Queue[dict[str, Any]]:
        return self._subscribers.subscribe()

    def subscribe_async(self, loop):
        return self._subscribers.subscribe_async(loop)

    def unsubscribe(self, subscriber: Queue[dict[str, Any]]) -> None:
        self._subscribers.unsubscribe(subscriber)

    @property
    def subscriber_count(self) -> int:
        return self._subscribers.count
