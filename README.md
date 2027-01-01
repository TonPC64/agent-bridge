# <img src="https://raw.githubusercontent.com/TonPC64/agent-bridge/main/dashboard/public/favicon.svg" width="40" height="40" alt=""> Agent Bridge

**Connect AI agents across MCP, A2A and ACP.**

[![PyPI version](https://img.shields.io/pypi/v/agent-bridge-mcp.svg?label=PyPI)](https://pypi.org/project/agent-bridge-mcp/)

Agent Bridge lets GitHub Copilot CLI, Claude Code, Codex and Hermes delegate
tasks to remote [A2A](https://a2a-protocol.org) agents and local
[ACP](https://agentclientprotocol.com) agents through one MCP server.
Give a local agent a [custom role](#give-an-acp-agent-a-role), route a task
by capability and follow its progress in the optional dashboard.

[Install](#install-from-pypi) · [Documentation](https://tonpc64.github.io/agent-bridge/docs/) · [Try the live demo](https://tonpc64.github.io/agent-bridge/) · [GitHub](https://github.com/TonPC64/agent-bridge) · [MIT License](https://github.com/TonPC64/agent-bridge/blob/main/LICENSE)

## Dashboard preview

Open an agent card to inspect its skills and instructions, or select a task
to see its status and recent activity. The [demo](https://tonpc64.github.io/agent-bridge/)
uses mock data. Agent edits last until refresh and playground replies are simulated.

![Agent Bridge dashboard showing connected agents and task activity](https://github.com/TonPC64/agent-bridge/releases/download/v0.3.0/dashboard-desktop.png)

[Mobile preview](https://github.com/TonPC64/agent-bridge/releases/download/v0.3.0/dashboard-mobile.png) · [Run the demo locally](#frontend-mock-data)

## Choose your setup

Both profiles need Python 3.11 or later and [`uv`](https://docs.astral.sh/uv/).
Building the dashboard from source also requires Node.js 24.15 or later
in the 24.x series. The PyPI package includes the built dashboard.

### Install from PyPI

Use `agent-bridge-mcp` for new installs. The previous package,
[`agent-bridge`](https://pypi.org/project/agent-bridge/), is deprecated.
Existing installations keep working. To switch, remove the old package from the target environment
before installing `agent-bridge-mcp` with the same extras. Both packages provide
the same Python module and command paths.

The package provides the `agent-bridge` and `agent-bridge-dashboard` commands.

```bash
uvx --from agent-bridge-mcp agent-bridge
uv tool install agent-bridge-mcp
claude mcp add agent-bridge -- uvx --from agent-bridge-mcp agent-bridge
```

The dashboard needs the extra:

```bash
uvx --from 'agent-bridge-mcp[dashboard]' agent-bridge-dashboard
```

### MCP only

Install and run the MCP bridge only. This does not require Node.js/npm or a
dashboard frontend build.

```bash
git clone https://github.com/TonPC64/agent-bridge.git
cd agent-bridge
uv sync --locked
```

### MCP + dashboard

Install the optional dashboard web runtime, then build its bundled frontend
assets. Node.js and npm are needed only for this build (or frontend
development), not to run an already-built dashboard.

```bash
git clone https://github.com/TonPC64/agent-bridge.git
cd agent-bridge
uv sync --extra dashboard --locked
npm --prefix dashboard ci
npm --prefix dashboard run build
```

For development and tests, use `uv sync --all-extras --locked`; it includes
the Python packages needed by the dashboard test suite. The commands below use
`/absolute/path/to/agent-bridge`. Replace it with the absolute path to your
clone; do not copy another user's path.

### Configure A2A agents

Create `.agent-bridge.json` in the repository root:

```json
{
  "agents": {
    "example-agent": {
      "url": "https://agent.example.invalid",
      "headers": {
        "Authorization": "Bearer REPLACE_WITH_YOUR_TOKEN"
      }
    }
  }
}
```

Use the base URL of an A2A agent; the bridge requests its
`/.well-known/agent-card.json` automatically. Remove `Authorization` (or use
an empty `headers` object) when the agent does not require authentication.
The registry can contain secrets, so do not commit it and restrict its file
permissions where appropriate.

The registry location is resolved in this order:

1. `AGENT_BRIDGE_CONFIG`
2. `.agent-bridge.json` in the bridge process's current directory
3. `~/.config/agent-bridge/agents.json`

For a host that starts the MCP command outside the repository, set
`AGENT_BRIDGE_CONFIG` to an absolute path in that host's MCP environment. You
can also add a verified agent at runtime with `a2a_add_agent` (see [Adding a new agent](docs/adding-an-agent.md)); by default it
writes to the resolved registry file.

### Connect local coding agents via ACP

Try the [echo and coding examples](https://github.com/TonPC64/agent-bridge/tree/main/examples/acp)
without an API key. The walkthrough shows how to run a custom stdio agent
with `acp://custom`, stream replies and review a one-time permission request.

Install and sign in to the CLI you want to use. From the checkout, run
`uv pip install -e ".[acp]"` or `uv pip install -e ".[acp,dashboard]"` for
the dashboard too. Use that environment's bridge executable in your MCP host.

Copilot and Antigravity provide their own ACP commands. For Codex or
Claude Code, install the adapter you need and put its executable on the
MCP host's PATH.

```sh
npm install -g @agentclientprotocol/codex-acp
npm install -g @agentclientprotocol/claude-agent-acp
```

Add entries to `~/.config/agent-bridge/agents.json` or set `AGENT_BRIDGE_CONFIG`
to a trusted registry in both the bridge and dashboard environments. Replace
`~/projects/example` with the project directory. Keep existing HTTP agents
in the same `agents` object.

```json
{
  "agents": {
    "copilot_local": {"url": "acp://copilot", "cwd": "~/projects/example"},
    "agy_local": {"url": "acp://agy", "cwd": "~/projects/example"},
    "codex_local": {"url": "acp://codex", "cwd": "~/projects/example"},
    "reviewer": {
      "url": "acp://claude",
      "cwd": "~/projects/example",
      "description": "Reviews changes for regressions and missing tests.",
      "project": "example",
      "capabilities": ["review"],
      "usd_per_million": {"input": 3, "output": 15}
    }
  }
}
```

Restart the bridge and dashboard. The **ACP** badge identifies local agents.
For these entries, `a2a_list_agents` checks the SDK, CLI and directory. The
first message starts `copilot --acp`, `agy acp --disable-telemetry`,
`codex-acp` or `claude-agent-acp` over
stdio. The CLI runs with your account's access to files and services. Only
use trusted MCP clients and workspaces. The bridge rejects ACP entries in
automatically discovered project files and through `a2a_add_agent`.

#### Give an ACP agent a role

Open the agent card and choose **Edit agent** to set a description and
role instructions. The optional `role_instructions` field overrides
`instructions_file` for new sessions. Clear it to use the file again.
Both sources are visible to dashboard and MCP users. Keep secrets out.

Set `description` for the agent card. Each `capabilities` entry appears as
a skill and opts the agent into routing for that capability and project.
To give the reviewer above a prompt, create a trusted UTF-8 file such as
`~/.config/agent-bridge/roles/reviewer.md` and add
`"instructions_file": "~/.config/agent-bridge/roles/reviewer.md"` to its entry.
For example, the file could contain “Review the diff for regressions. Cite
the affected file and line for each finding.”

**ACP sends this file to the CLI and potentially its model provider.** Check
existing ACP entries before upgrading. The dashboard and agent list also
display the file, so keep secrets out of it. Use an absolute path or `~/`.
Missing, empty, invalid UTF-8 or oversized files (over 20,000 characters)
block new sessions. The bridge prepends the role to the first user message
of each session. Start a new session to pick up edits. A prompt cannot
enforce tool permissions. HTTP agents keep their display-only behavior.

#### Use an ACP session

* Call `a2a_send_message` with an agent name and message. Omit `provider`.
  Pass the returned `context_id` for a follow-up after completion. Each turn
  has its own task ID. The bridge keeps up to eight sessions, closes them
  after ten idle minutes, and forgets them on restart.
* By default, for `input_required`, show the action to the user. Send `allow_once` only
  after explicit approval, or `reject_once`, with the same `task_id`.
  The MCP client is responsible for obtaining that decision. The bridge
  never selects a permanent permission.
* Poll or cancel through the same bridge process. Canceling a turn closes
  its session. Turns have a 30-minute limit including permission waits.
* The dashboard shows plan steps, tool titles and replies. It sums ACP
  `token_usage` updates for each turn. Agents that only report context
  size or cumulative session usage show **Tokens not reported**.

### Review ACP permissions on the dashboard

Set a strong `AGENT_BRIDGE_DASHBOARD_TOKEN` on the **dashboard** and enable
`AGENT_BRIDGE_DASHBOARD=1` and `AGENT_BRIDGE_ACP_CONTROLS=1` on the **bridge**.
Restart both using the same private activity database. Keep the dashboard
on loopback or use TLS and restricted network access. Anyone with the token
or write access to this database can authorize actions. Only share these
with trusted operators.

Sign in to see open sessions. Inspect the agent, task and requested tool
title before choosing **Allow once** or **Reject once**. Reject unclear
requests. **Close session** stops the local process and cancels active work.
The first valid decision wins. Controls expire after 15 seconds without a
bridge heartbeat. With this mode on, the bridge refuses permission replies
over MCP, including when the dashboard is unavailable. A dashboard without
a configured token cannot list sessions or submit decisions.

### Route a task or run a workflow

For either HTTP or ACP entries, set `capabilities` explicitly in your trusted
registry to opt into routing. For example, call
`a2a_route_message(capability="review", project="example", message="Review the diff")`.
The bridge matches the exact capability and project. Omitting the project selects
only agents without a project. It checks enabled agents by ascending sum of
input and output rates, with unpriced agents last and ties sorted by name.
Availability means an accessible agent card or a local CLI and workspace.
Login or model calls can still fail. The bridge never retries a dispatched
prompt on another agent. Use the returned `agent` for follow-ups.

Call `a2a_run_workflow(agents=["planner", "developer", "reviewer"], message="Fix the failing tests")`
with 2–8 configured names. Each step receives the original goal and the
previous reply as untrusted data. Only choose agents you trust with both.
The workflow stops on failure, rejection or cancellation. The default wait
is 60 seconds per step. If a `workflow_id` is returned, resolve any outstanding
input request, then call `a2a_run_workflow(workflow_id=...)` on the same bridge
to poll and continue. The bridge retains the latest 32 paused workflows in memory.

### Register the MCP server

Each host should start the same local checkout command:

```text
uv run --directory /absolute/path/to/agent-bridge agent-bridge
```

This uses the editable installation created above. Configure the host with
the following portable path placeholder.

**GitHub Copilot CLI** — add this server to `~/.copilot/mcp-config.json`:

```json
{
  "mcpServers": {
    "agent-bridge": {
      "type": "stdio",
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/absolute/path/to/agent-bridge",
        "agent-bridge"
      ]
    }
  }
}
```

**Claude Code:**

```bash
claude mcp add agent-bridge -- uv run --directory /absolute/path/to/agent-bridge agent-bridge
```

**Codex** — add this to `~/.codex/config.toml`:

```toml
[mcp_servers.agent-bridge]
command = "uv"
args = ["run", "--directory", "/absolute/path/to/agent-bridge", "agent-bridge"]
```

**Hermes:** use its MCP server registration UI or command, choose a `stdio`
server, and supply the command `uv` with these arguments:

```text
run --directory /absolute/path/to/agent-bridge agent-bridge
```

Restart the host after registration, then call `a2a_list_agents` to confirm
that the registry is available and the agents are reachable.

### Expose the interactive Codex CLI as A2A (opt-in)

With Codex CLI 0.150.1 installed, run this separate adapter in another
terminal:

```bash
uv run python3 examples/run_codex_interactive_a2a.py
```

It binds only to `127.0.0.1:9013`, publishes
`/.well-known/agent-card.json`, and registers a temporary unique entry in the
resolved registry. The exact entry is removed on graceful shutdown. It starts
`codex app-server --stdio` directly; it does not use `codex exec` or attach to
an existing terminal TUI. Each adapter process starts one new ephemeral
app-server thread. `--thread-id ID` may resume a known persisted thread only
when app-server reports `canAcceptDirectInput: true`.

Use `--port` for another loopback port and `--codex-bin` when `codex` is not on
the launcher PATH. The adapter has no public bind, token, or credential-file
configuration.

## Tools

| Tool | Purpose |
|---|---|
| `a2a_list_agents` | List agents with skills, reachability, and bridge `version` |
| `a2a_send_message` | Send a message; continue a task with `task_id` |
| `a2a_get_task` | Poll a task started earlier |
| `a2a_wait_task` | Wait until a running task finishes, requests input, or times out |
| `a2a_get_artifact` | Read a paginated slice of a locally saved artifact or oversized output |
| `a2a_cancel_task` | Cancel a running task |
| `a2a_add_agent` | Register an agent by URL |
| `a2a_route_message` | Pick an available agent by capability, project, cost/latency (`prefer`), and optional `max_usd_per_million` (`input + output <= max_usd_per_million`; excludes unpriced agents) |
| `a2a_broadcast` | Send the same prompt concurrently to 2–8 unique agents with a shared `group_id` |
| `a2a_manage_sessions` | List local sessions, stop one with `close_context_id`, or reset an idle session with `reset_context_id` (returns `reset: true` and `previous_task_id`). Resume via `a2a_send_message(context_id=...)` |
| `a2a_run_workflow` | Run an ordered list of agents, resume a paused workflow, or pass `synthesizer` for parallel → synthesize |

`a2a_send_message` waits up to `timeout_s` (60 seconds by default). If a task
is still running, it returns `done: false` with a `task_id`; poll it with
`a2a_get_task`. If an agent returns `state: "input_required"`, call
`a2a_send_message` again with the same `task_id` unless the request directs you to the dashboard.

## Dashboard

The optional standalone dashboard shows configured agents, their
status/skills, and live task activity from bridge processes on the same
machine. Health checks run every minute while the directory is open.
**Check health** measures A2A card fetch time or validates a local ACP
adapter and workspace. Disabled agents are skipped.

Set `AGENT_BRIDGE_DASHBOARD_TOKEN` before starting the dashboard to unlock
**Add agent**, **Edit agent**, removal and **Playground**. Anyone with the
token can change the registry and run agents with your account's permissions.
Use trusted workspaces and connections only. The playground sends real
prompts and records replies in activity history. Keep saved headers and
custom ACP commands in the trusted registry file.
See the [setup guide](https://tonpc64.github.io/agent-bridge/docs/) for examples.

Install the `dashboard` profile and build the assets before starting it:

```bash
cd /absolute/path/to/agent-bridge
uv sync --extra dashboard --locked
npm --prefix dashboard ci
npm --prefix dashboard run build
uv run agent-bridge-dashboard
```

It listens only on `127.0.0.1:9100` by default. Open
`http://127.0.0.1:9100` on the same machine.

### Run with Docker

A single pure multi-stage **Alpine** image (`node:24-alpine` for the dashboard
bundle, `alpine:latest` non-root Python runtime) supports both the dashboard and
MCP stdio server. Multi-arch images (`linux/amd64`, `linux/arm64`) are published
to GitHub Container Registry on `main` and `v*` releases with `zstd` layer
compression as `ghcr.io/tonpc64/agent-bridge:latest`.

```bash
export AGENT_BRIDGE_DASHBOARD_TOKEN="$(openssl rand -hex 32)"
docker compose up -d
```

Or run the published image directly in **dashboard** (default) or **MCP-only** mode
using the same config directory and env vars:

```bash
# Dashboard
docker run --rm -p 127.0.0.1:9100:9100 \
  -e AGENT_BRIDGE_DASHBOARD_HOST=0.0.0.0 \
  -e AGENT_BRIDGE_DASHBOARD_TOKEN="$(openssl rand -hex 32)" \
  -v "$HOME/.config/agent-bridge:/var/lib/agent-bridge/.config/agent-bridge" \
  ghcr.io/tonpc64/agent-bridge:latest

# MCP stdio server (same image, switch via AGENT_BRIDGE_MODE=mcp)
docker run --rm -i \
  -e AGENT_BRIDGE_MODE=mcp \
  -v "$HOME/.config/agent-bridge:/var/lib/agent-bridge/.config/agent-bridge" \
  ghcr.io/tonpc64/agent-bridge:latest
```

Keep the host port bound to `127.0.0.1` and place a TLS reverse proxy with
network controls in front of it for remote access. Never expose the dashboard
directly to the public internet.

### Streamable HTTP MCP transport

By default `agent-bridge` uses `stdio`. To run a shared MCP server over HTTP
(for example in Docker on a LAN box), set `AGENT_BRIDGE_TRANSPORT=http`.
Binding to a non-loopback host requires `AGENT_BRIDGE_MCP_TOKEN`:

```bash
export AGENT_BRIDGE_MCP_TOKEN="$(openssl rand -hex 32)"
docker run --rm -p 127.0.0.1:9200:9200 \
  -e AGENT_BRIDGE_MODE=mcp \
  -e AGENT_BRIDGE_TRANSPORT=http \
  -e AGENT_BRIDGE_MCP_HOST=0.0.0.0 \
  -e AGENT_BRIDGE_MCP_PORT=9200 \
  -e AGENT_BRIDGE_MCP_TOKEN="$AGENT_BRIDGE_MCP_TOKEN" \
  -v "$HOME/.config/agent-bridge:/var/lib/agent-bridge/.config/agent-bridge" \
  ghcr.io/tonpc64/agent-bridge:latest
```

Connect MCP hosts to `http://127.0.0.1:9200/mcp` with header
`Authorization: Bearer <AGENT_BRIDGE_MCP_TOKEN>`. Place a TLS reverse proxy in
front of the endpoint for remote access.

### Standalone binaries (no Python required)

Each `v*` GitHub Release attaches single-file PyInstaller executables for
`agent-bridge` and `agent-bridge-dashboard` (built with both `acp` and
`dashboard` extras bundled) plus SHA-256 checksums:

- `linux-x64`, `linux-arm64`
- `macos-arm64`
- `windows-x64`

Download the matching binary, mark it executable on macOS/Linux (`chmod +x`),
and configure your MCP host with its absolute path:

```bash
claude mcp add a2a -- /absolute/path/to/agent-bridge-macos-arm64
```

Binaries are currently unsigned. On macOS Gatekeeper you may need to run
`xattr -d com.apple.quarantine /path/to/agent-bridge-macos-arm64`; on Windows
SmartScreen choose **More info → Run anyway** after verifying the SHA-256
checksum.

### Token usage per task

Each task shows the latest token count reported by its agent. Open **view details**
or **view more** for input, output, and total tokens. A reported zero appears as
**0 tokens**. Older tasks and agents that omit usage show **Tokens not reported**.

The bundled Codex CLI, Claude Code, Copilot CLI, and Antigravity CLI examples
forward usage when available. Other A2A agents can attach a task-level snapshot
to the task or its response message, for example

```json
{"metadata": {"usage": {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500}}}
```

If the agent omits the total, the bridge adds input and output when both are
available. Repeated updates replace the previous count for that task. On an
existing installation, rebuild the dashboard and restart the dashboard,
bridge, and updated agents. Keep `AGENT_BRIDGE_DASHBOARD=1` enabled on the bridge.

**Usage and cost** groups recent tasks by handling agent, project or local
creation day within the selected period and agent filter. Success is the
share of finished tasks that completed successfully. Average duration
uses creation to last update for completed, failed, canceled and rejected
tasks, even when an agent omits token counts. Supply your own
`usd_per_million` rates. The example prices above are illustrative.
Estimates use reported input and output counts at the configured rates
when both counts are available. Cache discounts, subscriptions and tiered
pricing may change actual charges. Check the reported and priced task
counts for gaps. The dashboard is limited to retained task records.

Open task details for a live timeline of the latest 32 events. It groups
consecutive reply chunks and keeps up to 240 characters per preview.
Plan text, tool titles and replies may contain sensitive content. Protect
the activity database and the dashboard accordingly.

### Frontend mock data

To run the dashboard UI without the Python service or SSE, use the opt-in mock
mode. It includes representative agents and task activity for screenshots:

```bash
cd /absolute/path/to/agent-bridge/dashboard
npm ci
npm run dev:mock -- --host 127.0.0.1
```

Open the local URL printed by Vite. Normal builds use the live dashboard API
and SSE. The [Pages workflow](.github/workflows/pages.yml) rebuilds the demo
when dashboard changes land on `main`. To reproduce the hosted build from
the repository root, run `VITE_BASE=/agent-bridge/ npm --prefix dashboard run build:demo`.

Enable reporting for every bridge process whose activity should appear in the
dashboard. Add this environment variable to the MCP server configuration (or
when launching it manually):

```bash
AGENT_BRIDGE_DASHBOARD=1 uv run --directory /absolute/path/to/agent-bridge agent-bridge
```

Bridge processes without that flag keep activity in memory and do not appear
in the shared dashboard. The dashboard can start before or after them.
Each MCP host (Claude, Hermes, Codex) can set `AGENT_BRIDGE_CLIENT_NAME` to its own name.

| Environment variable | Default | Purpose |
|---|---|---|
| `AGENT_BRIDGE_CONFIG` | — | Absolute path to the agents JSON registry |
| `AGENT_BRIDGE_DASHBOARD` | unset (off) | Set to `1` to persist this bridge process's activity |
| `AGENT_BRIDGE_ACP_CONTROLS` | unset (off) | Set to `1` on the bridge for authenticated dashboard session controls |
| `AGENT_BRIDGE_ACTIVITY_DB` | `~/.config/agent-bridge/activity.sqlite3` | Shared SQLite activity database |
| `AGENT_BRIDGE_ACTIVITY_SOURCE` | `remote` | Source label for activity written by compatible processes |
| `AGENT_BRIDGE_CLIENT_NAME` | `agent-bridge` | Label this bridge sends as X-A2A-Source and records as the source of its own activity. |
| `AGENT_BRIDGE_DASHBOARD_HOST` | `127.0.0.1` | Dashboard bind address |
| `AGENT_BRIDGE_DASHBOARD_PORT` | `9100` | Dashboard port |
| `AGENT_BRIDGE_DASHBOARD_TOKEN` | unset (off) | Optional bearer token that protects the dashboard and API |
| `AGENT_BRIDGE_DASHBOARD_LOCAL_ORIGINS` | unset (off) | Opt-in sign-in-free access on local `localhost`/`*.localhost` origins (token required, proxy headers rejected) |
| `AGENT_BRIDGE_REDACT` | unset (off) | Set to `1` to mask common secrets/emails in dashboard REST/SSE outputs |
| `AGENT_BRIDGE_TRANSPORT` | `stdio` | MCP transport: `stdio` or `http` (Streamable HTTP) |
| `AGENT_BRIDGE_MCP_HOST` | `127.0.0.1` | Bind host for `AGENT_BRIDGE_TRANSPORT=http` |
| `AGENT_BRIDGE_MCP_PORT` | `9200` | Bind port for `AGENT_BRIDGE_TRANSPORT=http` |
| `AGENT_BRIDGE_MCP_PATH` | `/mcp` | Endpoint path for `AGENT_BRIDGE_TRANSPORT=http` |
| `AGENT_BRIDGE_MCP_TOKEN` | unset | Bearer token required for non-loopback `http` MCP binds |
| `AGENT_BRIDGE_MCP_TOKENS` | unset | Named per-client tokens (`client:token,...` or JSON map) for Streamable HTTP |
| `AGENT_BRIDGE_MCP_RATE_LIMIT` | unset (`0` = off) | Optional requests-per-minute limit per client/IP on Streamable HTTP |
| `AGENT_BRIDGE_MAX_CONCURRENCY` | unset (0 = unlimited) | Optional concurrency cap for `a2a_broadcast` fan-out |
| `AGENT_BRIDGE_MAX_OUTPUT_CHARS` | `200000` | Truncate oversized A2A replies (`0` disables capping; full text saved for `a2a_get_artifact`) |
| `AGENT_BRIDGE_ARTIFACT_DIR` | `~/.config/agent-bridge/artifacts` | Directory for paginated saved artifacts |
| `AGENT_BRIDGE_MCP_TASKS` | unset (off) | Set to `1` to advertise `io.modelcontextprotocol/tasks` and attach `mcp_task` status mapping |
| `AGENT_BRIDGE_OTEL` | unset (off) | Set to `1` to emit optional OpenTelemetry spans when `opentelemetry` is installed |
| `COPILOT_DISABLE_BUILTIN_MCPS` | unset (off) | Optional fast mode on `examples/run_copilot_main_dev.py` |
| `AGENT_BRIDGE_HERMES_AUDIT` | unset | Read-only override for Hermes' `a2a_audit.jsonl` |
| `HERMES_HOME` | unset | Used to find `$HERMES_HOME/a2a_audit.jsonl` when no override is set |

### LAN deployment

The dashboard can be exposed deliberately on a trusted LAN without a token by
setting an explicit non-loopback bind. This mode has no authentication, so use
it only on a private, trusted network; never expose it to the public internet.

For protected LAN access, set a strong token and put the service behind a
TLS-terminating reverse proxy with its own network access controls:

```bash
export AGENT_BRIDGE_DASHBOARD_HOST=0.0.0.0
export AGENT_BRIDGE_DASHBOARD_TOKEN="$(openssl rand -hex 32)"
uv run agent-bridge-dashboard
```

When a token is set, dashboard HTML, static assets, API routes, and SSE routes
all require it. Browser users enter it once at `/login`; the resulting
HttpOnly, same-site session cookie lets EventSource reconnect normally. API clients
can instead send `Authorization: Bearer <token>`. The service never
logs the token. A token authenticates access but does not encrypt traffic, so
do not use the direct HTTP LAN endpoint across untrusted networks; use HTTPS
at the reverse proxy.

For macOS, the `launchd/com.example.agent-bridge-dashboard.plist` template can
run the dashboard at login. Replace its `__REPO__` and `__HOME__` placeholders
before installing it as a LaunchAgent.

### Dashboard frontend development

Node.js 24.15+ and npm are only required to work on the frontend or rebuild
its bundled assets:

```bash
cd /absolute/path/to/agent-bridge/dashboard
npm ci
npm run dev
```

Vite prints the development URL (normally `http://localhost:5173`). Build the
assets consumed by the Python dashboard with `npm run build`.

## Copilot A2A server

The optional Copilot example requires an authenticated `copilot` CLI:

```bash
PYTHONPATH=examples:src python3 examples/run_copilot_main_dev.py 9010 --cwd /path/to/default/repository
```

It binds to `127.0.0.1` because it runs Copilot with `--allow-all-tools`.
Its incoming activity can use the same opt-in shared SQLite store and is
shown with source and destination fields in the dashboard.

The dashboard can also read Hermes' native audit file without modifying
Hermes. It checks `AGENT_BRIDGE_HERMES_AUDIT`, then
`$HERMES_HOME/a2a_audit.jsonl`, then `~/.hermes/a2a_audit.jsonl`.

## Development and tests

For coding-agent instructions, start with [`AGENTS.md`](AGENTS.md).
The project includes guides for [setup](skills/setup/SKILL.md),
[delegating tasks](skills/a2a-delegate/SKILL.md) and [contributing](skills/contribute/SKILL.md).

Run the Python test suite from the repository root:

```bash
uv sync --all-extras --locked
uv run pytest -v
```

Run dashboard tests or make a production dashboard build from `dashboard/`:

```bash
npm test
npm run build
```

CI runs the Python suite on Python 3.11, validates `uv.lock`, and
runs the dashboard install, tests, and production build on the latest Node.js
24 release.

`tests/test_integration.py` runs an A2A agent in-process and exercises the
bridge end to end.
