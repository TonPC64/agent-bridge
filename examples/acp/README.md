# Run a local ACP agent

Both examples use the Python ACP SDK over stdin and stdout. They run offline
without an API key or model. Use the current repository checkout for custom
commands. The 0.2.0 release supports only the four built-in adapters.

- [Echo](echo_agent.py) returns your text unchanged.
- [Coding](coding_agent.py) shows a plan and requests permission to read
  `src/mcp_a2a_bridge/config.py`. If allowed, it parses the file with Python's
  AST and streams the names of classes and functions. Every prompt runs the
  same demonstration. It never executes the source or edits files.

## Start with a separate registry

Run these commands from the repository root in a POSIX shell with Python 3.11+
and uv. The temporary registry and activity log keep your normal agents and
task history separate.

```sh
uv sync --locked --inexact --extra acp --extra dashboard
demo=$(mktemp -d)
export A2A_BRIDGE_CONFIG="$demo/agents.json"
export A2A_BRIDGE_ACTIVITY_DB="$demo/activity.sqlite3"
export A2A_BRIDGE_DASHBOARD=1
export A2A_BRIDGE_ACP_CONTROLS=0
.venv/bin/python - <<'PY'
import json, os, sys
from pathlib import Path

registry = json.loads(Path("examples/acp/agents.example.json").read_text())
for agent in registry["agents"].values():
    agent["cwd"] = str(Path.cwd())
    if "command" in agent:
        agent["command"][0] = sys.executable
Path(os.environ["A2A_BRIDGE_CONFIG"]).write_text(json.dumps(registry, indent=2))
PY
```

Optional dashboard preview in the same shell, using a separate loopback port
and Node.js 24.15+ for the frontend build.

```sh
npm --prefix dashboard ci && npm --prefix dashboard run build
A2A_BRIDGE_DASHBOARD_HOST=127.0.0.1 A2A_BRIDGE_DASHBOARD_PORT=9110 \
  .venv/bin/a2a-mcp-bridge-dashboard &
dashboard_pid=$!
```

Open [the demo dashboard](http://127.0.0.1:9110). To stop it later, run
`kill "$dashboard_pid"`. These examples report no token usage.

## Send a message

Start your MCP client from that shell with `.venv/bin/a2a-mcp-bridge` as
its stdio server. For clients with an environment allowlist, pass the four
exported variables above explicitly. Use the same server connection throughout.

1. Call `a2a_list_agents(refresh=true)`. Look for `echo` and `coding` with
   `protocol="acp"` and `reachable=true`. Discovery checks the executable and
   working directory. The first prompt launches the process.
2. Call `a2a_send_message(agent="echo", message="Hello ACP!")`.
   Expect `completed` and `Hello ACP!`. Pass the returned `context_id` for a
   follow-up in the same session.
3. Call `a2a_send_message(agent="coding", message="List definitions")`.
   Expect `input_required`. Review the file and operation with the user.
4. After their explicit decision, call
   `a2a_send_message(agent="coding", task_id="<returned task_id>", message="allow_once")`
   or use `reject_once` to decline. Approval returns names including
   `load_registry`. Rejection returns `Inspection declined.` in the reply.
   The dashboard task timeline shows the plan, tool and decision.

[The sample registry](agents.example.json) also includes disabled Copilot,
Antigravity, Codex and Claude Code entries. Follow the
[provider setup](../../README.md#connect-local-coding-agents-via-acp)
before enabling them. Those providers can incur charges.

## Connect your own agent

Copy the echo entry into your trusted user registry or an explicitly selected
`A2A_BRIDGE_CONFIG` file. Give it a unique name, set `url` to `acp://custom`,
and replace `command` with an array containing an absolute executable path
and its arguments. The bridge expands `~` in the executable and `cwd`.
It passes each remaining argument literally, without shell expansion.
Use an absolute working directory. Relative script arguments resolve there.

Only use commands and workspaces you trust. The process runs with your
account's privileges. Keep credentials out of arguments. The bridge refuses
ACP entries in automatically discovered project registries and through
`a2a_add_agent`. Keep stdout reserved for ACP and log to stderr.
