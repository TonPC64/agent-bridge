from pathlib import Path

import pytest

from agent_bridge.config import ConfigError, parse_registry
from agent_bridge.permissions import SessionPermissionStore, is_safe_read_only


@pytest.mark.parametrize(
    "title",
    [
        "read_file",
        "read_file src/app.py",
        "view_file README.md",
        "list_dir src",
        "grep foo src/",
        "git status",
        "git diff HEAD",
    ],
)
def test_is_safe_read_only_accepts_known_reads(title):
    assert is_safe_read_only(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "",
        "write_file src/app.py",
        "edit src/app.py",
        "rm -rf /tmp/foo",
        "run shell command",
        "bash -c 'ls'",
        "read_file foo.txt && rm bar",
        "git push origin main",
        "unknown_custom_tool",
        "read_file\nwrite_file",
    ],
)
def test_is_safe_read_only_rejects_write_shell_and_unknown(title):
    assert is_safe_read_only(title) is False


def test_session_permission_store_grant_expiry_and_revoke():
    store = SessionPermissionStore()
    assert store.is_allowed("read_file a.py", now=10.0) is False

    grant = store.grant_read_only(ttl_seconds=60.0)
    assert store.active_count(now=grant.expires_at - 1) == 1
    assert store.is_allowed("read_file a.py", now=grant.expires_at - 1) is True
    # Write actions are never auto-approved even with an active read grant.
    assert store.is_allowed("write_file a.py", now=grant.expires_at - 1) is False
    # Expired grant stops allowing reads.
    assert store.is_allowed("read_file a.py", now=grant.expires_at + 1) is False
    assert store.active_count(now=grant.expires_at + 1) == 0

    store.grant_read_only(ttl_seconds=60.0)
    assert store.revoke_all() == 1
    assert store.active_count() == 0


def test_session_permission_store_allowlist_only_matches_safe_reads():
    store = SessionPermissionStore()
    allowlist = ("read_file", "write_file")
    assert store.is_allowed("read_file src/x.py", allowlist) is True
    assert store.is_allowed("write_file src/x.py", allowlist) is False


def test_parse_registry_validates_permission_allowlist(monkeypatch, tmp_path):
    cfg = tmp_path / "agents.json"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG", str(cfg))
    registry = parse_registry(
        cfg,
        {
            "agents": {
                "local": {
                    "url": "acp://codex",
                    "cwd": str(tmp_path),
                    "permission_allowlist": ["read_file", "git diff"],
                }
            }
        },
    )
    assert registry.agents["local"].permission_allowlist == ("read_file", "git diff")

    with pytest.raises(ConfigError):
        parse_registry(
            cfg,
            {
                "agents": {
                    "remote": {
                        "url": "http://127.0.0.1:9000",
                        "permission_allowlist": ["read_file"],
                    }
                }
            },
        )


def test_is_safe_read_only_enforces_structured_kind():
    assert is_safe_read_only("read_file src/app.py", kind="read") is True
    assert is_safe_read_only("search foo", kind="search") is True
    # Non-read kinds are denied even if the title looks like a read.
    assert is_safe_read_only("read_file src/app.py", kind="execute") is False
    assert is_safe_read_only("read_file src/app.py", kind="edit") is False
    assert is_safe_read_only("read_file src/app.py", kind="delete") is False
    assert is_safe_read_only("read_file src/app.py", kind="other") is False

    store = SessionPermissionStore()
    store.grant_read_only(ttl_seconds=60.0)
    assert store.is_allowed("read_file src/app.py", kind="read") is True
    assert store.is_allowed("read_file src/app.py", kind="execute") is False
