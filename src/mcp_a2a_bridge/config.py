"""Load and persist the shared A2A agent registry. No network, no A2A imports."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "a2a-bridge" / "agents.json"
LOCAL_CONFIG_NAME = ".a2a-agents.json"
ENV_VAR = "A2A_BRIDGE_CONFIG"
MAX_INSTRUCTIONS_CHARS = 20_000


class ConfigError(Exception):
    """The registry file exists but cannot be used."""


def read_instructions(path: Path) -> str:
    if not path.is_file():
        raise OSError("Expected a regular instructions file")
    with path.open(encoding="utf-8") as source:
        return source.read(MAX_INSTRUCTIONS_CHARS + 1)


@dataclass(frozen=True)
class AgentEntry:
    name: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    instructions_file: str | None = None
    enabled: bool = True  # False = listed on the dashboard but never contacted or used
    provider: str | None = None  # Optional provider label for grouping on the dashboard
    cwd: str | None = None
    project: str | None = None
    capabilities: tuple[str, ...] = ()
    usd_per_million: dict[str, float] | None = None
    command: tuple[str, ...] = field(default=(), repr=False)
    description: str | None = None

    @property
    def is_acp(self) -> bool:
        return self.url.startswith("acp://")


@dataclass
class Registry:
    path: Path | None
    agents: dict[str, AgentEntry]


def resolve_config_path(
    env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> Path:
    env = os.environ if env is None else env
    cwd = Path.cwd() if cwd is None else cwd

    override = env.get(ENV_VAR)
    if override:
        return Path(override).expanduser()

    local = cwd / LOCAL_CONFIG_NAME
    if local.is_file():
        return local

    return DEFAULT_CONFIG_PATH


def load_registry(path: Path) -> Registry:
    if not path.is_file():
        return Registry(path=path, agents={})

    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f'{path} must be a JSON object with an "agents" key')

    specs = raw.get("agents", {})
    if not isinstance(specs, dict):
        raise ConfigError(f'{path}: "agents" must be an object')

    agents: dict[str, AgentEntry] = {}
    for name, spec in specs.items():
        if not isinstance(spec, dict):
            raise ConfigError(f'{path}: agent "{name}" must be an object')

        url = spec.get("url")
        if not isinstance(url, str) or not url:
            raise ConfigError(f'{path}: agent "{name}" is missing a "url" string')

        headers = spec.get("headers", {})
        if not isinstance(headers, dict):
            raise ConfigError(f'{path}: agent "{name}" has a non-object "headers"')

        project = spec.get("project")
        roles = spec.get("capabilities", [])
        rates = spec.get("usd_per_million")
        if project is not None and (not isinstance(project, str) or not project.strip()):
            raise ConfigError(f'Agent "{name}" requires a nonempty project label')
        if not isinstance(roles, list) or not all(isinstance(role, str) and role.strip() for role in roles):
            raise ConfigError(f'Agent "{name}" capabilities must be a list of names')
        if rates is not None and (
            not isinstance(rates, dict) or set(rates) != {"input", "output"}
            or not all(type(v) in (float, int) and 0 <= v <= 1e9 for v in rates.values())
        ):
            raise ConfigError(f'Agent "{name}" requires nonnegative input and output USD rates')
        cwd = None
        description = None
        if roles or url.startswith("acp://"):
            override = os.environ.get(ENV_VAR)
            if path != DEFAULT_CONFIG_PATH and not (override and Path(override).expanduser() == path):
                raise ConfigError(f'Agent "{name}" requires a trusted registry set with {ENV_VAR}')
        if url.startswith("acp://"):
            cwd = spec.get("cwd")
            if not isinstance(cwd, str) or not Path(cwd).expanduser().is_absolute() or headers:
                raise ConfigError(f'ACP agent "{name}" requires an absolute cwd and no headers')
            description = spec.get("description")
            if description is not None and (not isinstance(description, str) or not description.strip()):
                raise ConfigError(f'ACP agent "{name}" requires a nonempty description string')
            instructions = spec.get("instructions_file")
            if instructions is not None and (
                not isinstance(instructions, str) or "\0" in instructions
                or not (instructions.startswith("~/") or Path(instructions).is_absolute())
            ):
                raise ConfigError(f'ACP agent "{name}" requires an absolute instructions_file path')

        command = ()
        if url.rstrip("/") == "acp://custom":
            argv = spec.get("command")
            if not isinstance(argv, list) or not argv or not all(
                isinstance(arg, str) and "\0" not in arg for arg in argv
            ):
                raise ConfigError(f'ACP agent "{name}" requires a command array of strings')
            executable = Path(argv[0])
            if argv[0].startswith("~/"):
                executable = executable.expanduser()
            if not executable.is_absolute():
                raise ConfigError(f'ACP agent "{name}" requires an absolute command executable')
            command = (str(executable), *argv[1:])
        elif "command" in spec:
            raise ConfigError(f'Agent "{name}" can only specify command with acp://custom')

        agents[name] = AgentEntry(
            name=name,
            url=url.rstrip("/"),
            headers={str(k): str(v) for k, v in headers.items()},
            instructions_file=spec.get("instructions_file") or None,
            enabled=spec.get("enabled", True) is not False,
            provider=(spec.get("provider") or "").strip() or None,
            cwd=cwd,
            project=project,
            capabilities=tuple(roles),
            usd_per_million=rates,
            command=command,
            description=description,
        )

    return Registry(path=path, agents=agents)


def save_agent(path: Path, entry: AgentEntry) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    raw: dict = {"agents": {}}
    if path.is_file():
        try:
            existing = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
        if isinstance(existing, dict):
            raw = existing
            if not isinstance(raw.get("agents"), dict):
                raw["agents"] = {}

    previous = raw["agents"].get(entry.name, {})
    if previous.get("capabilities") or previous.get("url", "").startswith("acp://"):
        raise ConfigError("Cannot replace a trusted agent through MCP")

    # keep hand-edited keys (e.g. instructions_file) when re-saving an entry
    raw["agents"][entry.name] = {
        **previous,
        "url": entry.url,
        "headers": entry.headers,
    }
    path.write_text(json.dumps(raw, indent=2) + "\n")


def set_enabled(path: Path, name: str, enabled: bool) -> None:
    """Flip one agent's "enabled" flag in the registry file, keeping everything else."""
    raw = json.loads(path.read_text())
    if name not in raw.get("agents", {}):
        raise KeyError(name)
    raw["agents"][name]["enabled"] = enabled
    path.write_text(json.dumps(raw, indent=2) + "\n")
