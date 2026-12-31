"""Normalize task-level token counts without retaining provider metadata."""

from collections.abc import Mapping

# Protobuf Struct and JavaScript both represent numbers as doubles.
MAX_COUNT = 2**53 - 1


def token_usage(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None

    def count(*keys: str) -> int | None:
        for key in keys:
            if key in raw:
                value = raw[key]
                if type(value) in (int, float) and 0 <= value <= MAX_COUNT and int(value) == value:
                    return int(value)
        return None

    inputs = count("input_tokens", "prompt_tokens", "inputTokens", "promptTokens")
    # Anthropic reports cache reads and writes separately from uncached input.
    if inputs is not None:
        inputs += (count("cache_creation_input_tokens") or 0) + (count("cache_read_input_tokens") or 0)
        if inputs > MAX_COUNT:
            inputs = None
    outputs = count("output_tokens", "completion_tokens", "outputTokens", "completionTokens")
    total = count("total_tokens", "totalTokens")
    if inputs is not None and outputs is not None and total is None and inputs + outputs <= MAX_COUNT:
        total = inputs + outputs
    counts = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total}
    return {key: value for key, value in counts.items() if value is not None} or None


def token_delta(
    previous: Mapping[str, int] | None, current: Mapping[str, int] | None
) -> dict[str, int] | None:
    """Compute non-negative token deltas between two normalized usage snapshots."""
    curr = token_usage(current)
    if not curr:
        return None
    prev = token_usage(previous) or {}
    deltas: dict[str, int] = {}
    for key, value in curr.items():
        if key in prev:
            diff = value - prev[key]
            if diff > 0:
                deltas[key] = diff
        elif value > 0:
            deltas[key] = value
    return deltas or None
