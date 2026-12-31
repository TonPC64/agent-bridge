import io
import json
from pathlib import Path

from agent_bridge.cli import build_agents_snippet, detect_adapters, dispatch_cli, run_doctor, run_init


def test_detect_adapters_reports_installed_and_missing():
    def fake_which(binary: str, path: str | None = None) -> str | None:
        return "/usr/local/bin/agy" if binary == "agy" else None

    def fake_version(exe: str) -> str | None:
        return "agy 1.2.3"

    adapters = detect_adapters(which=fake_which, probe_version=fake_version)
    by_name = {item["name"]: item for item in adapters}
    assert by_name["agy"]["installed"] is True
    assert by_name["agy"]["version"] == "agy 1.2.3"
    assert by_name["codex"]["installed"] is False


def test_build_agents_snippet_includes_only_installed_adapters(tmp_path):
    adapters = [
        {"name": "agy", "binary": "agy", "url": "acp://agy", "installed": True, "path": "/usr/bin/agy", "version": "1.0"},
        {"name": "codex", "binary": "codex-acp", "url": "acp://codex", "installed": False, "path": None, "version": None},
    ]
    snippet = build_agents_snippet(adapters, cwd="/tmp/workspace", roles_dir=tmp_path / "roles")
    assert set(snippet["agents"]) == {"agy_local"}
    entry = snippet["agents"]["agy_local"]
    assert entry["url"] == "acp://agy"
    assert entry["cwd"] == "/tmp/workspace"
    assert entry["instructions_file"] == str(tmp_path / "roles" / "reviewer.md")


def test_run_doctor_outputs_status_and_snippet(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "agent_bridge.cli.detect_adapters",
        lambda: [
            {"name": "copilot", "binary": "copilot", "url": "acp://copilot", "installed": True, "path": "/usr/bin/copilot", "version": "copilot 0.9"},
        ],
    )
    buf = io.StringIO()
    code = run_doctor(["--cwd", "/tmp/proj", "--config-dir", str(tmp_path)], stream=buf)
    output = buf.getvalue()
    assert code == 0
    assert "copilot 0.9" in output
    assert '"copilot_local"' in output


def test_run_init_creates_roles_and_config_without_overwriting(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "agent_bridge.cli.detect_adapters",
        lambda: [
            {"name": "agy", "binary": "agy", "url": "acp://agy", "installed": True, "path": "/usr/bin/agy", "version": "1.0"},
        ],
    )
    buf = io.StringIO()
    code = run_init(["--cwd", "/tmp/proj", "--config-dir", str(tmp_path)], stream=buf)
    assert code == 0
    reviewer = tmp_path / "roles" / "reviewer.md"
    config = tmp_path / "agents.json"
    assert reviewer.is_file()
    assert json.loads(config.read_text())["agents"]["agy_local"]["url"] == "acp://agy"

    reviewer.write_text("custom role", encoding="utf-8")
    buf2 = io.StringIO()
    run_init(["--cwd", "/tmp/proj", "--config-dir", str(tmp_path)], stream=buf2)
    assert reviewer.read_text(encoding="utf-8") == "custom role"
    assert "Skipped existing role" in buf2.getvalue()

    buf3 = io.StringIO()
    run_init(["--cwd", "/tmp/proj", "--config-dir", str(tmp_path), "--force"], stream=buf3)
    assert reviewer.read_text(encoding="utf-8") != "custom role"


def test_dispatch_cli_returns_none_for_default_mcp_mode():
    assert dispatch_cli([]) is None
    assert dispatch_cli(["--unknown"]) is None


def test_dispatch_cli_handles_help_and_version():
    help_buf = io.StringIO()
    assert dispatch_cli(["--help"], stream=help_buf) == 0
    assert "doctor" in help_buf.getvalue()
    assert "init" in help_buf.getvalue()
    assert "AGENT_BRIDGE_TRANSPORT=http" in help_buf.getvalue()

    ver_buf = io.StringIO()
    assert dispatch_cli(["--version"], stream=ver_buf) == 0
    assert ver_buf.getvalue().startswith("agent-bridge ")
