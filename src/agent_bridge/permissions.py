"""Session-scoped and TTL-bound permission grants for safe read-only ACP actions."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

DEFAULT_READ_GRANT_TTL_S = 600.0

_SAFE_READ_PREFIXES = (
    "read_file",
    "read file",
    "read ",
    "view_file",
    "view file",
    "view ",
    "list_dir",
    "list_files",
    "list ",
    "search",
    "grep",
    "glob",
    "find_files",
    "find ",
    "cat ",
    "git status",
    "git diff",
    "git log",
)

_UNSAFE_PATTERN = re.compile(
    r"(?i)(?:\b(?:write|edit|delete|remove|rm|mv|cp|mkdir|touch|chmod|chown|"
    r"exec|execute|shell|bash|zsh|sh|powershell|run|command|install|uninstall|"
    r"push|pull|reset|clean|commit|rebase|merge|patch|create|modify|update|"
    r"overwrite|truncate|curl|wget|python|node|npm|uv|pip|sudo)\b|[>|;&`])"
)


_SAFE_READ_KINDS = frozenset({"read", "search"})


def is_safe_read_only(title: str, kind: str | None = None) -> bool:
    """Return True only for conservatively recognized read-only tool requests.

    When structured ACP ``kind`` metadata is present, only ``read`` and
    ``search`` are eligible; any other kind is immediately denied even if the
    title looks read-only. Unknown, write, shell, or destructive actions always
    return False so they remain gated on explicit per-task approval.
    """
    if kind is not None:
        normalized_kind = kind.strip().lower()
        if normalized_kind and normalized_kind not in _SAFE_READ_KINDS:
            return False
    normalized = title.strip().lower()
    if not normalized or "\n" in normalized or "\r" in normalized:
        return False
    if _UNSAFE_PATTERN.search(normalized):
        return False
    if normalized in {"read", "read_file", "view", "view_file", "list", "list_dir", "list_files", "search", "grep", "glob"}:
        return True
    return any(normalized.startswith(prefix) for prefix in _SAFE_READ_PREFIXES)


@dataclass(frozen=True)
class PermissionGrant:
    scope: str
    expires_at: float

    def is_active(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return current < self.expires_at


class SessionPermissionStore:
    """Tracks TTL-bound read-only permission grants for one ACP session."""

    def __init__(self) -> None:
        self._grants: list[PermissionGrant] = []

    def grant_read_only(self, ttl_seconds: float = DEFAULT_READ_GRANT_TTL_S) -> PermissionGrant:
        if ttl_seconds <= 0:
            raise ValueError("Grant TTL must be positive")
        grant = PermissionGrant(scope="read_only", expires_at=time.monotonic() + ttl_seconds)
        self._prune()
        self._grants.append(grant)
        return grant

    def _prune(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._grants = [g for g in self._grants if g.is_active(current)]

    def is_allowed(
        self,
        title: str,
        allowlist: tuple[str, ...] = (),
        *,
        kind: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Check whether a safe read-only action is covered by an active grant or allowlist."""
        if not is_safe_read_only(title, kind=kind):
            return False
        normalized = title.strip().lower()
        for entry in allowlist:
            rule = entry.strip().lower()
            if rule and (normalized == rule or normalized.startswith(rule + " ") or normalized.startswith(rule + ":")):
                return True
        self._prune(now)
        return any(grant.scope == "read_only" for grant in self._grants)

    def revoke_all(self) -> int:
        count = len(self._grants)
        self._grants.clear()
        return count

    def active_count(self, *, now: float | None = None) -> int:
        self._prune(now)
        return len(self._grants)
