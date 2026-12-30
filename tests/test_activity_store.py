import time
import sqlite3

from mcp_a2a_bridge.activity_store import SQLiteActivityStore


def _entry(entry_id: str, updated_at: float, **overrides) -> dict:
    base = {
        "id": entry_id,
        "agent": "planner",
        "kind": "send_message",
        "state": "working",
        "text": "hi",
        "created_at": updated_at,
        "updated_at": updated_at,
    }
    base.update(overrides)
    return base


def test_upsert_then_get_round_trips(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.upsert(_entry("t1", 100.0))

    got = store.get("t1")

    assert got == _entry("t1", 100.0)


def test_upsert_same_id_replaces_state_but_keeps_created_at(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.upsert(_entry("t1", 100.0, state="working"))
    store.upsert(_entry("t1", 200.0, state="completed", created_at=999.0))

    got = store.get("t1")

    assert got["state"] == "completed"
    assert got["created_at"] == 100.0
    assert got["updated_at"] == 200.0


def test_list_orders_newest_updated_first(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.upsert(_entry("t1", 100.0))
    store.upsert(_entry("t2", 200.0))

    assert [e["id"] for e in store.list()] == ["t2", "t1"]


def test_eviction_drops_oldest_updated_when_over_maxsize(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3", maxsize=1)
    store.upsert(_entry("t1", 100.0))
    store.upsert(_entry("t2", 200.0))

    assert [e["id"] for e in store.list()] == ["t2"]


def test_second_instance_sees_first_instances_writes(tmp_path):
    """Simulates two separate bridge processes sharing one SQLite file."""
    path = tmp_path / "activity.sqlite3"
    first = SQLiteActivityStore(path)
    first.upsert(_entry("t1", time.time()))

    second = SQLiteActivityStore(path)

    assert [e["id"] for e in second.list()] == ["t1"]


def test_resolve_activity_db_path_uses_env_override(monkeypatch, tmp_path):
    from mcp_a2a_bridge.activity_store import resolve_activity_db_path

    override = tmp_path / "custom.sqlite3"
    monkeypatch.setenv("A2A_BRIDGE_ACTIVITY_DB", str(override))

    assert resolve_activity_db_path() == override


def test_resolve_activity_db_path_defaults_when_unset(monkeypatch):
    from mcp_a2a_bridge.activity_store import DEFAULT_ACTIVITY_DB, resolve_activity_db_path

    monkeypatch.delenv("A2A_BRIDGE_ACTIVITY_DB", raising=False)

    assert resolve_activity_db_path() == DEFAULT_ACTIVITY_DB


def test_delete_removes_the_row(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.upsert(_entry("t1", 100.0))

    store.delete("t1")

    assert store.get("t1") is None
    assert store.list() == []


def test_delete_of_nonexistent_id_is_a_harmless_noop(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    store.upsert(_entry("t1", 100.0))

    store.delete("does-not-exist")

    assert [e["id"] for e in store.list()] == ["t1"]


def test_connections_have_a_short_busy_timeout(tmp_path):
    """A contended write must fail fast (not wait out Python sqlite3's ~5s
    default) now that ActivityLog.record() survives store failures."""
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")

    with store._connect() as connection:
        (busy_timeout_ms,) = connection.execute("PRAGMA busy_timeout").fetchone()

    assert busy_timeout_ms == 1000


def test_existing_database_gains_origin_columns(tmp_path):
    path = tmp_path / "activity.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE activity (id TEXT PRIMARY KEY, agent TEXT NOT NULL, kind TEXT NOT NULL, "
            "state TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)"
        )

    store = SQLiteActivityStore(path)
    store.upsert(_entry("t1", 1.0, source="copilot", destination="codex"))

    assert store.get("t1")["source"] == "copilot"


def test_usage_survives_migration_restart_and_a_poll_without_counts(tmp_path):
    path = tmp_path / "activity.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE activity (id TEXT PRIMARY KEY, agent TEXT, kind TEXT, state TEXT, "
            "text TEXT, created_at REAL, updated_at REAL)"
        )
        db.execute("INSERT INTO activity VALUES ('old', 'a', 'get_task', 'completed', 'ok', 1, 1)")
    store = SQLiteActivityStore(path)
    assert "usage" not in store.get("old")
    store.upsert(_entry("t1", 2, usage={"input_tokens": 7, "output_tokens": 0, "extra": "omit"}))
    other = SQLiteActivityStore(path)
    other.upsert(_entry("t1", 3, kind="get_task"))
    assert other.list()[0]["usage"] == {"input_tokens": 7, "output_tokens": 0, "total_tokens": 7}
    other.upsert(_entry("t1", 4, usage={"total_tokens": 12}))
    assert store.get("t1")["usage"] == {"total_tokens": 12}


def test_activity_updated_at_index_exists(tmp_path):
    store = SQLiteActivityStore(tmp_path / "activity.sqlite3")
    with store._connect() as connection:
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(activity)")}
    assert "idx_activity_updated_at" in indexes
