"""Thread-safe, coalescing snapshot subscriptions for SSE streams."""

from __future__ import annotations

import asyncio
import queue
import threading
from typing import Any


class SnapshotSubscribers:
    """Fan out the newest complete snapshot without blocking publishers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._async_waiters: dict[queue.Queue[dict[str, Any]], tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def subscribe_async(
        self, loop: asyncio.AbstractEventLoop
    ) -> tuple[queue.Queue[dict[str, Any]], asyncio.Event]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        event = asyncio.Event()
        with self._lock:
            self._subscribers.add(subscriber)
            self._async_waiters[subscriber] = (loop, event)
        return subscriber, event

    def unsubscribe(self, subscriber: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)
            self._async_waiters.pop(subscriber, None)

    def publish(self, snapshot: dict[str, Any]) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
            waiters = tuple(self._async_waiters.values())
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(snapshot)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                except queue.Empty:
                    pass
                try:
                    subscriber.put_nowait(snapshot)
                except queue.Full:
                    pass
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # Loop already closed during shutdown.

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._subscribers)
