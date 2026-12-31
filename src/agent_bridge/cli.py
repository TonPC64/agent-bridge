"""Diagnostic and onboarding CLI subcommands for agent-bridge (stdlib-only)."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Callable

ADAPTERS: dict[str, tuple[str, str]] = {
    "codex": ("codex-acp", "acp://codex"),
    "claude": ("claude-agent-acp", "acp://claude"),
    "copilot": ("copilot", "acp://copilot"),
    "agy": ("agy", "acp://agy"),
}

STARTER_ROLES: dict[str, str] = {
    "reviewer.md": (
        "You are a careful code reviewer. Focus on correctness, security, edge cases, "
        "and test coverage. Do not edit files; report concrete findings with file paths "
        "and suggested fixes.\n"
    ),
    "planner.md": (
        "You are a software architect and planner. Produce concise, actionable plans "
        "with small vertical slices, key risks, and verification steps. Do not modify files.\n"
    ),
    "coder.md": (
        "You are a focused implementation partner. Make minimal, tested changes that match "
        "repository conventions, and report exact commands run to verify your edits.\n"
    ),
}


def _find_executable(binary: str, which: Callable[..., str | None] = shutil.which) -> str | None:
    return which(binary) or which(binary, path=str(Path.home() / ".local" / "bin"))


def _probe_version(executable: str) -> str | None:
    try:
        proc = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = (proc.stdout or proc.stderr or "").strip().splitlines()
    return output[0][:120] if output else None


def detect_adapters(
    *,
    which: Callable[..., str | None] = shutil.which,
    probe_version: Callable[[str], str | None] = _probe_version,
) -> list[dict]:
    found = []
    for name, (binary, url) in ADAPTERS.items():
        path = _find_executable(binary, which=which)
        version = probe_version(path) if path else None
        found.append(
            {
                "name": name,
                "binary": binary,
                "url": url,
                "installed": path is not None,
                "path": path,
                "version": version,
            }
        )
    return found


def build_agents_snippet(
    adapters: list[dict],
    *,
    cwd: str,
    roles_dir: Path,
) -> dict:
    agents: dict[str, dict] = {}
    reviewer_file = str(roles_dir / "reviewer.md")
    for item in adapters:
        if not item["installed"]:
            continue
        agents[f"{item['name']}_local"] = {
            "url": item["url"],
            "cwd": cwd,
            "description": f"Local {item['name']} agent via ACP",
            "capabilities": ["review", "plan"],
            "instructions_file": reviewer_file,
        }
    return {"agents": agents}


def run_doctor(argv: list[str] | None = None, *, stream=None) -> int:
    out = sys.stdout if stream is None else stream
    parser = argparse.ArgumentParser(prog="agent-bridge doctor", description="Check ACP adapters and configuration.")
    parser.add_argument("--cwd", default=str(Path.cwd()), help="Working directory to use in generated snippet.")
    parser.add_argument(
        "--config-dir",
        default=str(Path.home() / ".config" / "agent-bridge"),
        help="Directory for agents.json and roles/.",
    )
    args = parser.parse_args(argv)
    config_dir = Path(args.config_dir).expanduser()
    acp_installed = find_spec("acp") is not None
    adapters = detect_adapters()

    out.write(f"ACP SDK installed: {'yes' if acp_installed else 'no (install agent-bridge-mcp[acp])'}\n")
    out.write(f"Config path: {config_dir / 'agents.json'}\n")
    out.write("\nDetected CLIs:\n")
    for item in adapters:
        if item["installed"]:
            ver = f" ({item['version']})" if item["version"] else ""
            out.write(f"  [ok] {item['binary']}: {item['path']}{ver}\n")
        else:
            out.write(f"  [--] {item['binary']}: not found on PATH or ~/.local/bin\n")

    snippet = build_agents_snippet(adapters, cwd=str(Path(args.cwd).expanduser()), roles_dir=config_dir / "roles")
    if snippet["agents"]:
        out.write("\nSuggested agents.json snippet:\n")
        out.write(json.dumps(snippet, indent=2) + "\n")
    else:
        out.write("\nNo supported ACP CLIs detected. Install one (e.g. agy, copilot, codex-acp, claude-agent-acp).\n")
    return 0


def run_init(argv: list[str] | None = None, *, stream=None) -> int:
    out = sys.stdout if stream is None else stream
    parser = argparse.ArgumentParser(
        prog="agent-bridge init",
        description="Generate starter role templates and agents.json without overwriting existing files.",
    )
    parser.add_argument("--cwd", default=str(Path.cwd()), help="Default working directory for local ACP entries.")
    parser.add_argument(
        "--config-dir",
        default=str(Path.home() / ".config" / "agent-bridge"),
        help="Target directory for agents.json and roles/.",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite existing starter files.")
    args = parser.parse_args(argv)

    config_dir = Path(args.config_dir).expanduser()
    roles_dir = config_dir / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)

    for filename, content in STARTER_ROLES.items():
        target = roles_dir / filename
        if target.exists() and not args.force:
            out.write(f"Skipped existing role: {target}\n")
            continue
        target.write_text(content, encoding="utf-8")
        out.write(f"Wrote role template: {target}\n")

    config_path = config_dir / "agents.json"
    adapters = detect_adapters()
    snippet = build_agents_snippet(adapters, cwd=str(Path(args.cwd).expanduser()), roles_dir=roles_dir)
    if config_path.exists() and not args.force:
        out.write(f"Skipped existing config: {config_path}\n")
    else:
        config_path.write_text(json.dumps(snippet, indent=2) + "\n", encoding="utf-8")
        out.write(f"Wrote config: {config_path}\n")
    return 0


def _package_version() -> str:
    try:
        from importlib.metadata import version

        return version("agent-bridge-mcp")
    except Exception:
        return "unknown"


def _help_text() -> str:
    return (
        "usage: agent-bridge [command] [options]\n\n"
        "Run the Agent Bridge MCP server (stdio by default, or Streamable HTTP with AGENT_BRIDGE_TRANSPORT=http).\n\n"
        "commands:\n"
        "  doctor    Check ACP SDK, local agent CLIs, and print a suggested agents.json snippet.\n"
        "  init      Generate starter role templates and agents.json without overwriting existing files.\n\n"
        "options:\n"
        "  -h, --help     Show this help message and exit.\n"
        "  -V, --version  Show the installed version and exit.\n"
    )


def dispatch_cli(argv: list[str], *, stream=None) -> int | None:
    """Handle `agent-bridge doctor|init|--help|--version`; return None for normal MCP startup."""
    if not argv:
        return None
    out = stream if stream is not None else sys.stdout
    command, rest = argv[0], argv[1:]
    if command in {"-h", "--help"}:
        out.write(_help_text())
        return 0
    if command in {"-V", "--version"}:
        out.write(f"agent-bridge {_package_version()}\n")
        return 0
    if command == "doctor":
        return run_doctor(rest, stream=out)
    if command == "init":
        return run_init(rest, stream=out)
    return None
