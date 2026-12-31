---
name: setup
description: Install and run the MCP bridge or dashboard.
version: 0.1.0
author: TonPC64, Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Setup, MCP, Dashboard]
    related_skills: [contribute]
---

# Setup Skill

Use this workflow when installing or starting this project. Choose MCP-only unless the optional dashboard is needed.

## Prerequisites

- Python 3.11 or later
- `uv`
- Node.js 24.15+ and npm only for dashboard development or rebuilding dashboard assets

## Procedure

1. Install from PyPI (`uvx --from agent-bridge-mcp agent-bridge` or `uv tool install agent-bridge-mcp`; dashboard: `uvx --from 'agent-bridge-mcp[dashboard]' agent-bridge-dashboard`), or clone the GitHub repository and enter it.
2. Create the environment and choose one profile:
   - MCP-only: `uv venv --python 3.11` then `uv pip install -e .`.
   - MCP + dashboard: `uv venv --python 3.11` then `uv pip install -e ".[dashboard]"`.
3. Configure agents in `.agent-bridge.json` or set `AGENT_BRIDGE_CONFIG` to an absolute registry path. Treat headers as secrets and never commit the registry.
4. Register `uv run --directory /absolute/path/to/agent-bridge agent-bridge` with the selected MCP host.
5. For the dashboard profile, run `npm --prefix dashboard ci`, `npm --prefix dashboard run build`, then `uv run agent-bridge-dashboard`.
6. Enable activity reporting with `AGENT_BRIDGE_DASHBOARD=1` on each bridge process that should appear.
7. Use loopback by default. For trusted tokenless LAN access, explicitly set `AGENT_BRIDGE_DASHBOARD_HOST`; otherwise set `AGENT_BRIDGE_DASHBOARD_TOKEN` and put the service behind TLS and network controls.

## Verification

- `uv lock --check` succeeds.
- `uv run agent-bridge` starts without dashboard dependencies in MCP-only mode.
- Dashboard profile builds and serves `127.0.0.1:9100`.
- The dashboard token protects HTML, static assets, API, and SSE routes.

## Pitfalls

- MCP-only does not need Node/npm.
- A tokenless non-loopback dashboard is only for trusted LANs; never expose it to the public internet.
- Build the frontend after source changes; the Python service serves `dashboard/dist`.
- Do not copy personal paths or real tokens from examples.
