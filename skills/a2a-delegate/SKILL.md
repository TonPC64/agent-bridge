---
name: a2a-delegate
description: Auto-select between built-in subagents and agent-bridge (local ACP or remote A2A) delegation, then discover connected agents and run tasks through the agent-bridge MCP server.
version: 0.3.0
author: TonPC64
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [A2A, ACP, MCP, Delegation, Subagents, Agents]
    related_skills: [setup, llm-council]
---

# A2A Delegate Skill

Use this workflow to decide whether a task belongs on a **built-in subagent** or on **agent-bridge** (local ACP / remote A2A via the `agent-bridge` MCP server), and then delegate it safely.

## Auto-Select: Built-in Subagent vs. agent-bridge

Evaluate the task before dispatching. Default to **built-in subagents** for small, single-vendor steps; automatically switch to **agent-bridge** when any row below applies:

| Signal / Need | Use | Why |
|---|---|---|
| Fast, lightweight lookup, small refactor, or test run inside the current CLI | **Built-in subagent** | Lower startup overhead, same workspace, zero bridge hop |
| Multi-vendor / multi-model diversity (e.g., second-opinion review from another model family) | **agent-bridge** (ACP or A2A) | Avoids single-vendor blind spots by pairing CLIs like Claude Code, Codex, Copilot, and Antigravity |
| Reuse existing CLI auth & subscriptions (`agy`, `copilot`, `codex-acp`, `claude-agent-acp`) | **agent-bridge** (local ACP) | Runs under already signed-in local accounts without duplicate API keys |
| Remote, cloud, or cross-machine specialized agent | **agent-bridge** (remote A2A) | Built-in subagents cannot reach agents outside the current terminal |
| Reusable custom role (`instructions_file`) shared across MCP hosts | **agent-bridge** | Defined once in `~/.config/agent-bridge/agents.json` and callable from any MCP host |
| Centralized observability & explicit permission gating | **agent-bridge** + dashboard | Tracks plans, tool calls, token usage, and `input_required` approvals in one web UI |
| Unbiased, clean context isolation | **agent-bridge** | External agents start with a fresh context window free of parent conversation history |

### Choosing the right bridge tool

- **Specific agent known** (e.g., `codex_local`, `agy_local`, `llm_council`) → `a2a_send_message`
- **Same prompt to 2–8 agents in parallel** (compare answers side-by-side on the dashboard) → `a2a_broadcast(agents, message, timeout_s=60)`
- **Wait for a running task to finish or ask for input** → `a2a_wait_task(agent, task_id, timeout_s=60, poll_interval_s=1.0)`
- **Capability/role known, agent flexible** (e.g., `review`, `planning`) → `a2a_route_message(capability, message, project?)`
- **Sequential multi-agent handoff** (e.g., planner → implementer → reviewer) → `a2a_run_workflow(agents, message)`
- **Continue or inspect an existing ACP conversation** → `a2a_manage_sessions()` then `a2a_send_message` with its `context_id`

### Fallback rule

If `agent-bridge` is unavailable or `a2a_list_agents` returns no `enabled: true` and `reachable: true` agent matching the task, fall back to a built-in subagent (or execute directly) and note briefly why external delegation was skipped.

## MCP Tools (all 11)

- `a2a_list_agents(refresh=false)` — List configured A2A and ACP agents, reachability, `enabled` status, descriptions, skills, and the running bridge `version`. Set `refresh=true` to re-fetch cached agent cards.
- `a2a_send_message(agent, message, task_id?, context_id?, timeout_s=60, provider?)` — Send a prompt to an agent or continue an existing task. When output exceeds `AGENT_BRIDGE_MAX_OUTPUT_CHARS`, saves the full text and returns `artifact_id`.
- `a2a_get_task(agent, task_id)` — Fetch the current state and output of a previously started A2A or ACP task (persisted in SQLite when `AGENT_BRIDGE_DASHBOARD=1`).
- `a2a_wait_task(agent, task_id, timeout_s=60, poll_interval_s=1.0)` — Block until a running A2A or ACP task finishes, requests input, or `timeout_s` elapses (uses adaptive backoff up to `poll_interval_s`).
- `a2a_get_artifact(artifact_id, offset=0, limit=16000)` — Read a paginated slice of a locally saved artifact or oversized agent output.
- `a2a_cancel_task(agent, task_id)` — Cancel a running task that is no longer needed.
- `a2a_route_message(capability, message, project?, timeout_s=60, prefer="cost", max_usd_per_million?)` — Start a new task on a matching configured agent sorted by `cost` or `latency`. `max_usd_per_million` filters by `input + output <= max_usd_per_million` and excludes unpriced agents.
- `a2a_broadcast(agents, message, timeout_s=60)` — Send the same prompt concurrently to **2–8 unique agents**. Partial failures are isolated per agent and all tasks share a `group_id` for side-by-side comparison on the dashboard. Optionally cap fan-out concurrency with `AGENT_BRIDGE_MAX_CONCURRENCY`.
- `a2a_manage_sessions(close_context_id?, reset_context_id?)` — List this bridge's ACP sessions, close one, or reset an idle session without restarting its subprocess (returns `reset: true`, `reset_context_id`, and `previous_task_id`). Resume an idle session with `a2a_send_message` and its `context_id`. Trusted ACP entries also support optional `mcp_servers` passthrough. Lightweight ACP session metadata persists in SQLite (`/api/acp/sessions/history`).
- `a2a_run_workflow(agents?, message?, workflow_id?, timeout_s=60, synthesizer?)` — Share the goal and previous reply with each trusted participant in order, or pass `synthesizer` to fan out concurrently and synthesize replies. Paused workflows persist in SQLite when `AGENT_BRIDGE_DASHBOARD=1` (visible at `/api/workflows`).
- `a2a_add_agent(name, url, headers?, persist=true)` — Register a new A2A agent by base URL (verifies its agent card first; rejects unsafe schemes and cloud metadata endpoints; supports `${ENV_VAR}` header interpolation in config).

## Related CLI, Security & Dashboard Features

- **CLI onboarding & diagnostics:** `agent-bridge doctor`, `agent-bridge init`, `agent-bridge --help`, `agent-bridge --version`.
- **Dashboard observability:** Per-task `duration_ms`, `tool_calls`, `token_delta`, configured cost-rate badges, paused workflows (`/api/workflows`), and `group_id` side-by-side view for `a2a_broadcast`. Set `AGENT_BRIDGE_DASHBOARD=1` on bridge processes whose activity should appear in the dashboard.
- **Permission grants (ACP):** Dashboard supports `Allow once`, `Reject once`, session-scoped TTL read-only grants (`Allow read (10m)`), and `Revoke grants`.
- **Security & redaction:** `${ENV_VAR}` header interpolation in `agents.json`, opt-in `AGENT_BRIDGE_REDACT=1` masking on dashboard REST/SSE outputs, and opt-in `AGENT_BRIDGE_DASHBOARD_LOCAL_ORIGINS` (loopback `localhost`/`*.localhost` only, token required, proxy headers rejected).
- **Shared HTTP MCP transport:** Optional `AGENT_BRIDGE_TRANSPORT=http` (default `stdio`) on `127.0.0.1:9200/mcp` (customizable via `AGENT_BRIDGE_MCP_PATH`); non-loopback binds require `AGENT_BRIDGE_MCP_TOKEN` or named `AGENT_BRIDGE_MCP_TOKENS`. Optional `AGENT_BRIDGE_MCP_RATE_LIMIT` caps requests per minute per client/IP.
- **Output cap, artifacts, tasks & tracing:** `AGENT_BRIDGE_MAX_OUTPUT_CHARS` (default `200000`, `0` disables), `AGENT_BRIDGE_ARTIFACT_DIR`, opt-in `AGENT_BRIDGE_MCP_TASKS=1` (`io.modelcontextprotocol/tasks` mapping + `tasks/get` and `tasks/cancel` handlers), and opt-in `AGENT_BRIDGE_OTEL=1` (OpenTelemetry spans).
- **Copilot A2A fast mode:** Optional `COPILOT_DISABLE_BUILTIN_MCPS=1` on `examples/run_copilot_main_dev.py` skips built-in GitHub MCP startup and tool schemas for lower latency and fewer input tokens.

## Procedure

1. **Discover available agents.**
   - Call `a2a_list_agents` before delegating so you know which agents exist, their skills, and whether they are `enabled: true` and `reachable: true`.
   - Pick the agent whose advertised skills match the task (for example, a reviewer or council agent for read-only review/design, or a co-developer agent for repository edits).
   - If a needed agent is `enabled: false`, inform the user (it must be re-enabled on the dashboard or in the agent registry before use).

2. **Write a self-contained task prompt.**
   - State the concrete goal, relevant file paths/symbols, constraints, and expected output (read-only analysis vs. code edits + tests).
   - If the target coding agent supports workspace routing (check its skill examples), put `cwd: /absolute/path/to/repo` on the first line when targeting a repository other than its default.
   - If targeting an agent that supports provider selection (such as the local Copilot A2A agent), optionally pass `provider: "litellm-auto"` or `provider: "github"`.

3. **Dispatch the task.**
   - Call `a2a_send_message` with the chosen `agent`, `message`, and an appropriate `timeout_s` (use `120`–`300` for coding or thorough review tasks).

4. **Handle the response state.**
   - `completed` (`done: true`): Read the reply and verify the work.
   - `working` or `submitted` (`done: false` with a `task_id`): Call `a2a_wait_task(agent, task_id)` (or poll `a2a_get_task(agent, task_id)` with reasonable spacing) until `done: true`. Call `a2a_cancel_task(agent, task_id)` if the task is no longer needed.
   - For ACP permission requests, show the requested action to the user. Follow dashboard instructions when present. Otherwise send `allow_once` only after explicit user approval or send `reject_once` with the same task ID. Never approve automatically.
   - For other `input_required` responses, answer the agent's follow-up question by calling `a2a_send_message` again with the **same `task_id`** (and `context_id` if returned).
   - `failed`, `rejected`, or `canceled`: Surface the error clearly; retry with refined scope or fall back to another suitable reachable agent.

5. **Verify delegated work locally.**
   - Never assume a remote coding agent's edits are ready without checking. Inspect `git status` / `git diff` and run relevant tests locally before reporting completion.

## Pitfalls

- **No overlapping file edits:** Do not send two writing agents to edit the same files concurrently. Split work across independent files/branches, or run read-only reviewers alongside one writer.
- **Keep secrets out of prompts:** Never include tokens, API keys, passwords, or private credentials in `a2a_send_message` prompts or `a2a_add_agent` calls unless strictly required in auth headers.
- **Avoid tight polling loops:** When `done: false`, space out `a2a_get_task` calls so you do not flood the bridge or dashboard activity log.
- **Check reachability first:** If an agent returns unreachable after a restart, call `a2a_list_agents(refresh=true)` to refresh its cached card.
