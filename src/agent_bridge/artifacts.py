"""Bounded local storage and paginated reads for oversized A2A artifacts/replies."""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from pathlib import Path

DEFAULT_ARTIFACT_DIR = Path.home() / ".config" / "agent-bridge" / "artifacts"
DEFAULT_MAX_ARTIFACTS = 200
DEFAULT_PAGE_LIMIT = 16_000
MAX_PAGE_LIMIT = 100_000
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def resolve_artifact_dir() -> Path:
    override = os.environ.get("AGENT_BRIDGE_ARTIFACT_DIR", "").strip()
    return Path(override).expanduser() if override else DEFAULT_ARTIFACT_DIR


class ArtifactStore:
    """Save large text outputs to disk with LRU eviction and safe paginated reads."""

    def __init__(self, directory: Path | None = None, *, max_files: int = DEFAULT_MAX_ARTIFACTS) -> None:
        self.directory = Path(directory).expanduser() if directory is not None else resolve_artifact_dir()
        self.max_files = max(1, max_files)

    def _validate_id(self, artifact_id: str) -> str:
        clean = artifact_id.strip()
        if not _SAFE_ID.match(clean):
            raise ValueError("Invalid artifact_id")
        return clean

    def _evict(self) -> None:
        if not self.directory.is_dir():
            return
        files = sorted(
            (p for p in self.directory.glob("*.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for stale in files[self.max_files :]:
            stale.unlink(missing_ok=True)

    def save_text(
        self,
        text: str,
        *,
        name: str = "output",
        content_type: str = "text/plain",
        artifact_id: str | None = None,
    ) -> dict:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        clean_id = self._validate_id(artifact_id or uuid.uuid4().hex)
        payload = {
            "artifact_id": clean_id,
            "name": name,
            "content_type": content_type,
            "text": text,
            "total_chars": len(text),
        }
        target = self.directory / f"{clean_id}.json"
        fd = tempfile.NamedTemporaryFile(dir=self.directory, mode="w", encoding="utf-8", delete=False)
        tmp = Path(fd.name)
        try:
            with fd:
                json.dump(payload, fd)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        self._evict()
        return {
            "artifact_id": clean_id,
            "name": name,
            "content_type": content_type,
            "total_chars": len(text),
        }

    def read_page(self, artifact_id: str, *, offset: int = 0, limit: int = DEFAULT_PAGE_LIMIT) -> dict:
        clean_id = self._validate_id(artifact_id)
        if offset < 0:
            raise ValueError("offset must be nonnegative")
        if limit <= 0 or limit > MAX_PAGE_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE_LIMIT}")
        target = self.directory / f"{clean_id}.json"
        if not target.is_file():
            raise FileNotFoundError(f"Unknown artifact_id: {clean_id}")
        data = json.loads(target.read_text(encoding="utf-8"))
        text = str(data.get("text", ""))
        total = len(text)
        chunk = text[offset : offset + limit]
        next_offset = offset + len(chunk) if offset + len(chunk) < total else None
        return {
            "artifact_id": clean_id,
            "name": data.get("name", "output"),
            "content_type": data.get("content_type", "text/plain"),
            "offset": offset,
            "limit": limit,
            "total_chars": total,
            "text": chunk,
            "next_offset": next_offset,
        }
