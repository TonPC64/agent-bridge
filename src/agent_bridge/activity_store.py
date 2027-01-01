"""SQLite-backed shared activity storage for the multi-process dashboard."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from agent_bridge.usage import token_usage

DEFAULT_ACTIVITY_DB = Path.home() / ".config" / "agent-bridge" / "activity.sqlite3"


def resolve_activity_db_path() -> Path:
    """Where every bridge process writes to and the dashboard reads from.

    Single source of truth for AGENT_BRIDGE_ACTIVITY_DB resolution -- imported
    by both dashboard_service.py and server.py so the default path can never
    drift between the writer side and the reader side.
    """
    override = os.environ.get("AGENT_BRIDGE_ACTIVITY_DB")
    return Path(override).expanduser() if override else DEFAULT_ACTIVITY_DB


class SQLiteActivityStore:
    """Persist task activity entries so multiple bridge processes can share one log.

    Mirrors the upsert-by-id, TTL/LRU-eviction shape of
    ``agent_bridge.sqlite_task_store.SQLiteTaskStore``. WAL mode is enabled
    so one bridge's write does not block another bridge's write, or the
    dashboard's concurrent reads.
    """

    def __init__(self, path: Path, maxsize: int = 500) -> None:
        self._path = Path(path).expanduser()
        self._maxsize = maxsize
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: list[sqlite3.Connection] = []
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            try:
                os.chmod(self._path, 0o600)
            except OSError:
                pass
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS activity (
                    id TEXT PRIMARY KEY,
                    agent TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS acp_controls (
                    context_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, agent TEXT,
                    task_id TEXT, state TEXT, title TEXT, expires REAL, decision TEXT
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_activity_updated_at ON activity(updated_at DESC)"
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS acp_sessions (
                    context_id TEXT PRIMARY KEY,
                    agent TEXT NOT NULL,
                    cwd TEXT NOT NULL DEFAULT '',
                    last_state TEXT NOT NULL,
                    last_task_id TEXT,
                    summary TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    live INTEGER NOT NULL DEFAULT 0
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_acp_sessions_updated_at ON acp_sessions(updated_at DESC)"
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS workflows (
                    workflow_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS acp_task_results (
                    task_id TEXT PRIMARY KEY,
                    agent TEXT NOT NULL,
                    state TEXT NOT NULL,
                    text TEXT NOT NULL,
                    context_id TEXT,
                    done INTEGER NOT NULL,
                    usage TEXT,
                    updated_at REAL NOT NULL
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_acp_task_results_updated_at ON acp_task_results(updated_at DESC)"
            )
            connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(activity)")}
            for name in ("source", "destination"):
                if name not in columns:
                    connection.execute(f"ALTER TABLE activity ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            if "details" not in columns:
                connection.execute("ALTER TABLE activity ADD COLUMN details TEXT")
            if "usage" not in columns:
                connection.execute("ALTER TABLE activity ADD COLUMN usage TEXT")
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self._path)
            # busy_timeout is a per-connection setting (unlike journal_mode=WAL,
            # which persists in the DB file once set) and Python's sqlite3
            # default is ~5s, which would stall the caller for a full 5s before
            # raising under write contention -- now that a failure is survivable
            # (see ActivityLog.record()), fail fast instead.
            connection.execute("PRAGMA busy_timeout=1000")
            self._local.connection = connection
            with self._conn_lock:
                self._connections.append(connection)
        return connection

    def close(self) -> None:
        """Close all thread-local SQLite connections opened by this store."""
        with self._conn_lock:
            connections, self._connections = self._connections, []
        for connection in connections:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "connection"):
            delattr(self._local, "connection")

    def heartbeat(self, context_id, request_id, agent, task_id, state, title) -> None:
        # A new request ID invalidates every button from the previous state.
        with self._connect() as db:
            now = time.time()
            db.execute("DELETE FROM acp_controls WHERE expires <= ?", (now,))
            db.execute("""
                INSERT INTO acp_controls VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(context_id) DO UPDATE SET
                    decision=CASE WHEN request_id=excluded.request_id THEN decision END,
                    request_id=excluded.request_id, task_id=excluded.task_id, state=excluded.state,
                    title=excluded.title, expires=excluded.expires
            """, (context_id, request_id, agent, task_id, state, title, now + 15))

    def controls(self) -> list[dict]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""
                SELECT context_id, request_id, agent, task_id, state, title, decision IS NOT NULL AS pending
                FROM acp_controls WHERE expires > ? ORDER BY agent, context_id
            """, (time.time(),))]

    def decide(self, request_id: str, decision: str) -> bool:
        if decision not in {"allow_once", "allow_read_10m", "reject_once", "revoke_grants", "close"}:
            return False
        with self._connect() as db:
            return db.execute("""
                UPDATE acp_controls SET decision=?
                WHERE request_id=? AND expires > ? AND decision IS NULL
                  AND (? IN ('close', 'revoke_grants') OR state='input_required')
            """, (decision, request_id, time.time(), decision)).rowcount == 1

    def decision(self, request_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT decision FROM acp_controls WHERE request_id=? AND expires > ?",
                (request_id, time.time()),
            ).fetchone()
            return row[0] if row else None

    def drop_control(self, context_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM acp_controls WHERE context_id=?", (context_id,))

    def save_session(
        self,
        *,
        context_id: str,
        agent: str,
        cwd: str,
        last_state: str,
        last_task_id: str | None,
        summary: str = "",
        live: bool = True,
        maxsize: int = 100,
    ) -> None:
        """Persist lightweight session metadata (bounded summary, no raw prompts/secrets)."""
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO acp_sessions(context_id, agent, cwd, last_state, last_task_id, summary, updated_at, live)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(context_id) DO UPDATE SET
                    agent=excluded.agent,
                    cwd=excluded.cwd,
                    last_state=excluded.last_state,
                    last_task_id=excluded.last_task_id,
                    summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE acp_sessions.summary END,
                    updated_at=excluded.updated_at,
                    live=excluded.live
                """,
                (context_id, agent, cwd, last_state, last_task_id, summary[:240], time.time(), int(live)),
            )
            db.execute(
                """
                DELETE FROM acp_sessions WHERE context_id IN (
                    SELECT context_id FROM acp_sessions
                    ORDER BY updated_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (maxsize,),
            )

    def mark_session_closed(self, context_id: str, last_state: str = "closed") -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE acp_sessions SET live=0, last_state=?, updated_at=? WHERE context_id=?",
                (last_state, time.time(), context_id),
            )

    def list_sessions(self, limit: int = 50) -> list[dict]:
        with self._connect() as db:
            previous_factory = db.row_factory
            db.row_factory = sqlite3.Row
            try:
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT context_id, agent, cwd, last_state, last_task_id, summary, updated_at, live "
                        "FROM acp_sessions ORDER BY updated_at DESC LIMIT ?",
                        (limit,),
                    )
                ]
            finally:
                db.row_factory = previous_factory

    def save_workflow(self, workflow_id: str, payload: dict, *, maxsize: int = 32) -> None:
        """Persist a paused workflow snapshot with bounded LRU retention."""
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO workflows(workflow_id, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(workflow_id) DO UPDATE SET
                    payload=excluded.payload,
                    updated_at=excluded.updated_at
                """,
                (workflow_id, json.dumps(payload), time.time()),
            )
            db.execute(
                """
                DELETE FROM workflows WHERE workflow_id IN (
                    SELECT workflow_id FROM workflows
                    ORDER BY updated_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (maxsize,),
            )

    def pop_workflow(self, workflow_id: str) -> dict | None:
        """Atomically fetch and remove a persisted paused workflow."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            db.execute("DELETE FROM workflows WHERE workflow_id = ?", (workflow_id,))
            db.commit()
        try:
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None

    def list_workflows(self, limit: int = 32) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT workflow_id, updated_at FROM workflows ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [{"workflow_id": r[0], "updated_at": r[1]} for r in rows]

    def save_acp_task(
        self,
        *,
        task_id: str,
        agent: str,
        state: str,
        text: str,
        context_id: str | None,
        done: bool,
        usage: dict[str, int] | None = None,
        maxsize: int = 200,
    ) -> None:
        """Persist an ACP task result so polling can survive bridge restarts."""
        clean_usage = token_usage(usage)
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO acp_task_results(task_id, agent, state, text, context_id, done, usage, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    agent=excluded.agent,
                    state=excluded.state,
                    text=excluded.text,
                    context_id=excluded.context_id,
                    done=excluded.done,
                    usage=COALESCE(excluded.usage, acp_task_results.usage),
                    updated_at=excluded.updated_at
                """,
                (
                    task_id,
                    agent,
                    state,
                    text,
                    context_id,
                    int(done),
                    json.dumps(clean_usage) if clean_usage else None,
                    time.time(),
                ),
            )
            db.execute(
                """
                DELETE FROM acp_task_results WHERE task_id IN (
                    SELECT task_id FROM acp_task_results
                    ORDER BY updated_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (maxsize,),
            )

    def get_acp_task(self, agent: str, task_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT task_id, agent, state, text, context_id, done, usage "
                "FROM acp_task_results WHERE task_id = ? AND agent = ?",
                (task_id, agent),
            ).fetchone()
        if row is None:
            return None
        parsed_usage = None
        if row[6]:
            try:
                parsed_usage = token_usage(json.loads(row[6]))
            except (ValueError, TypeError):
                parsed_usage = None
        return {
            "task_id": row[0],
            "agent": row[1],
            "state": row[2],
            "text": row[3],
            "context_id": row[4],
            "done": bool(row[5]),
            "usage": parsed_usage,
        }

    def _evict(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            DELETE FROM activity WHERE id IN (
                SELECT id FROM activity
                ORDER BY updated_at ASC
                LIMIT MAX(0, (SELECT COUNT(*) FROM activity) - ?)
            )
            """,
            (self._maxsize,),
        )

    def upsert(self, entry: dict) -> None:
        entry = {"source": "", "destination": "", **entry}
        usage = token_usage(entry.get("usage"))
        entry["usage"] = json.dumps(usage) if usage else None
        entry["details"] = json.dumps(entry["details"]) if entry.get("details") else None
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO activity(id, agent, source, destination, kind, state, text, created_at, updated_at, usage, details)
                VALUES (:id, :agent, :source, :destination, :kind, :state, :text, :created_at, :updated_at, :usage, :details)
                ON CONFLICT(id) DO UPDATE SET
                    agent=excluded.agent,
                    source=excluded.source,
                    destination=excluded.destination,
                    kind=excluded.kind,
                    state=excluded.state,
                    text=excluded.text,
                    details=COALESCE(excluded.details, activity.details),
                    usage=COALESCE(excluded.usage, activity.usage),
                    updated_at=excluded.updated_at
                """,
                entry,
            )
            self._evict(connection)
            connection.commit()

    def get(self, entry_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, agent, source, destination, kind, state, text, created_at, updated_at, usage, details "
                "FROM activity WHERE id = ?",
                (entry_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    def list(self) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, agent, source, destination, kind, state, text, created_at, updated_at, usage, details "
                "FROM activity ORDER BY updated_at DESC"
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def delete(self, entry_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM activity WHERE id = ?", (entry_id,))
            connection.commit()

    @staticmethod
    def _row_to_dict(row: tuple) -> dict:
        keys = ("id", "agent", "source", "destination", "kind", "state", "text", "created_at", "updated_at", "usage", "details")
        entry = dict(zip(keys, row))
        if raw := entry.pop("details"):
            try:
                details = json.loads(raw)
                if isinstance(details, dict):
                    entry["details"] = details
            except (ValueError, TypeError):
                pass
        if raw := entry.pop("usage"):
            try:
                if usage := token_usage(json.loads(raw)):
                    entry["usage"] = usage
            except (ValueError, TypeError):
                pass
        if not entry["source"]:
            entry.pop("source")
        if not entry["destination"]:
            entry.pop("destination")
        return entry
