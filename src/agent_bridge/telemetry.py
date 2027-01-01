"""Optional OpenTelemetry tracing wrapper (no-op unless AGENT_BRIDGE_OTEL=1)."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

try:
    from opentelemetry import trace as _otel_trace
except ImportError:  # pragma: no cover - optional dependency
    _otel_trace = None


def otel_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return _otel_trace is not None and source.get("AGENT_BRIDGE_OTEL", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


@contextmanager
def span(name: str, attributes: Mapping[str, Any] | None = None) -> Iterator[Any]:
    """Start an OpenTelemetry span when enabled; otherwise yield None with zero overhead."""
    if not otel_enabled():
        yield None
        return
    tracer = _otel_trace.get_tracer("agent_bridge")
    with tracer.start_as_current_span(name) as current:
        if attributes:
            for key, value in attributes.items():
                if value is not None:
                    current.set_attribute(key, value)
        yield current
