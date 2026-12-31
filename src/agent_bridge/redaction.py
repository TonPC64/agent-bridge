"""Environment-variable secret interpolation and optional secret/PII redaction."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Ordered from most specific to most general so prefixes like "Bearer " keep context.
_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(authorization[\"']?\s*[:=]\s*[\"']?bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
)


def redaction_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("AGENT_BRIDGE_REDACT", "").strip().lower() in {"1", "true", "yes", "on"}


def interpolate_env(value: str, env: Mapping[str, str] | None = None) -> str:
    """Replace ``${VAR_NAME}`` placeholders with environment values.

    Raises ``KeyError`` with only the variable name (never secret values) if unset.
    """
    source = os.environ if env is None else env

    def replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name not in source or not source[var_name]:
            raise KeyError(var_name)
        return source[var_name]

    return _ENV_VAR_PATTERN.sub(replace, value)


def redact_secrets(text: str) -> str:
    """Mask common bearer tokens, API keys, and email addresses for display."""
    result = text
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_payload(value: Any) -> Any:
    """Return a copy of JSON-like snapshot data with display text fields redacted."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        return {
            key: (
                redact_payload(item)
                if key in {"text", "description", "title", "summary", "error", "instructions", "timeline", "tasks", "agents", "details"}
                or isinstance(item, (dict, list))
                else item
            )
            for key, item in value.items()
        }
    return value
