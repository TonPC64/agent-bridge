"""Bounded in-memory log of A2A task activity, for dashboard observability."""

from __future__ import annotations

import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from queue import Queue
from typing import Any

from agent_bridge.activity_store import SQLiteActivityStore
from agent_bridge.config import AgentEntry
from agent_bridge.snapshots import SnapshotSubscribers
from agent_bridge.usage import token_delta, token_usage

TEXT_PREVIEW_LIMIT = 4000
STORE_RETRY_COOLDOWN = 30.0


@dataclass
class TaskActivity:
    id: str
    agent: str
    kind: str
    state: str
    text: str
    created_at: float
    updated_at: float
    source: str = ""
    destination: str = ""
    usage: dict[str, int] | None = None
    details: dict | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent": self.agent,
            "kind": self.kind,
            "state": self.state,
            "text": self.text,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            **({"source": self.source} if self.source else {}),
            **({"destination": self.destination} if self.destination else {}),
            **({"details": self.details} if self.details else {}),
            **({"usage": self.usage} if self.usage else {}),
        }


class ActivityLog:
    """Bounded LRU log of task activity, keyed by task id.

    Mirrors the OrderedDict LRU shape of TTLTaskStore for consistency.
    """

    def __init__(
        self,
        maxsize: int = 500,
        store: SQLiteActivityStore | None = None,
        store_retry_cooldown: float = STORE_RETRY_COOLDOWN,
    ) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[str, TaskActivity] = OrderedDict()
        # A plain threading.Lock is used (not asyncio.Lock) because record()/list()
        # only do synchronous work while holding it and never await inside the
        # critical section. The main stdio MCP loop and the dashboard's uvicorn
        # loop run in different OS threads, and an asyncio.Lock is bound to the
        # loop that first awaits it, so cross-thread contention could hang the
        # primary stdio bridge. threading.Lock works safely across threads.
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._seq = 0
        self._persisted_seq: OrderedDict[str, int] = OrderedDict()
        self._subscribers = SnapshotSubscribers()
        self._store = store
        self._store_retry_cooldown = store_retry_cooldown
        self._store_paused_until = 0.0
        self._store_failure_reported = False

    @property
    def store(self) -> SQLiteActivityStore | None:
        return self._store

    async def record(
        self,
        *,
        task_id: str | None,
        agent: str,
        kind: str,
        state: str,
        text: str,
        replaces_task_id: str | None = None,
        source: str = "",
        usage: dict[str, int] | None = None,
        target: AgentEntry | None = None,
        event: str | None = None,
        group_id: str | None = None,
    ) -> TaskActivity:
        with self._lock:
            key = task_id or uuid.uuid4().hex
            now = time.time()
            self._seq += 1
            write_seq = self._seq
            preview = text[:TEXT_PREVIEW_LIMIT]

            replaced = None
            if replaces_task_id and replaces_task_id != key:
                replaced = self._entries.pop(replaces_task_id, None)
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                created_at = existing.created_at
            elif replaced is not None:
                created_at = replaced.created_at
            else:
                if len(self._entries) >= self._maxsize:
                    self._entries.popitem(last=False)  # evict oldest
                created_at = now

            usage = token_usage(usage)
            if not existing and replaced and not usage:
                usage = replaced.usage
            previous = existing or replaced
            details = dict(previous.details or {}) if previous else {}
            if target and target.project:
                details["project"] = target.project
            details["duration_ms"] = max(0, round((now - created_at) * 1000))
            if event == "tool_call":
                details["tool_calls"] = int(details.get("tool_calls", 0)) + 1
            if group_id:
                details["group_id"] = group_id
            if usage:
                delta = token_delta(previous.usage if previous else None, usage)
                if delta:
                    details["token_delta"] = delta
                details.pop("estimated_usd", None)
                if target and target.usd_per_million and "input_tokens" in usage and "output_tokens" in usage:
                    details["estimated_usd"] = sum(
                        usage[f"{side}_tokens"] * rate for side, rate in target.usd_per_million.items()
                    ) / 1_000_000
            if event and event != "token_usage":
                steps = list(details.get("timeline", []))
                item = {"at": now, "event": event, "text": preview[:240]}
                if steps and steps[-1]["event"] == event and (
                    event == "agent_message_chunk" or steps[-1]["text"] == item["text"]
                ):
                    steps[-1] = item
                else:
                    steps.append(item)
                details["timeline"] = steps[-32:]
            entry = TaskActivity(
                id=key,
                agent=agent,
                kind=kind,
                state=state,
                text=preview,
                created_at=created_at,
                updated_at=now,
                source=source,
                details=details or None,
                usage=usage or (existing.usage if existing else None),
            )
            self._entries[key] = entry
            store_payload = {**entry.to_dict(), "usage": usage} if self._store is not None else None
            snapshot = self._snapshot_locked() if self._subscribers.count else None

        if self._store is not None and store_payload is not None:
            with self._store_lock:
                if write_seq > self._persisted_seq.get(key, 0) and now >= self._store_paused_until:
                    try:
                        # A poll without counts must preserve newer usage from other writers.
                        self._store.upsert(store_payload)
                        if replaced is not None:
                            self._store.delete(replaces_task_id)
                        self._persisted_seq[key] = write_seq
                        self._persisted_seq.move_to_end(key)
                        while len(self._persisted_seq) > self._maxsize:
                            self._persisted_seq.popitem(last=False)
                        self._store_failure_reported = False
                    except Exception as exc:
                        # Anchor the cooldown to when the write actually failed.
                        self._store_paused_until = time.time() + self._store_retry_cooldown
                        if not self._store_failure_reported:
                            self._store_failure_reported = True
                            print(
                                "agent-bridge: shared activity store write failed, "
                                f"pausing shared-store writes for "
                                f"{self._store_retry_cooldown:g}s: {exc}",
                                file=sys.stderr,
                            )

        if snapshot is not None:
            self._subscribers.publish(snapshot)
        return entry

    async def list(self) -> list[TaskActivity]:
        with self._lock:
            return list(reversed(self._entries.values()))

    async def replace_all(self, entries: list[TaskActivity]) -> None:
        """Atomically swap the in-memory view and publish one snapshot.

        Used by the standalone dashboard service's poll loop (see
        dashboard_service.py), which reads the shared SQLiteActivityStore and
        pushes the result here instead of calling record() per entry -- one
        publish per poll tick, not one per row.
        """
        with self._lock:
            self._entries = OrderedDict((entry.id, entry) for entry in reversed(entries))
            snapshot = self._snapshot_locked() if self._subscribers.count else None
        if snapshot is not None:
            self._subscribers.publish(snapshot)

    def subscribe(self) -> Queue[dict[str, Any]]:
        return self._subscribers.subscribe()

    def subscribe_async(self, loop):
        return self._subscribers.subscribe_async(loop)

    def unsubscribe(self, subscriber: Queue[dict[str, Any]]) -> None:
        self._subscribers.unsubscribe(subscriber)

    @property
    def subscriber_count(self) -> int:
        return self._subscribers.count

    def _snapshot_locked(self) -> dict[str, list[dict[str, Any]]]:
        return {"tasks": [entry.to_dict() for entry in reversed(self._entries.values())]}
