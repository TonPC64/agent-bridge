import { useState } from "react";
import { request } from "./AgentTools";
import { DetailDialog } from "./DetailDialog";
import type { TaskActivity } from "./TaskList";

export interface AgentSkill {
  id: string;
  name: string;
  description: string;
  tags: string[];
  examples: string[];
}

export interface Agent {
  name: string;
  configured_url: string;
  reachable: boolean;
  enabled?: boolean;
  provider?: string;
  protocol?: "acp";
  cwd?: string;
  project?: string;
  capabilities?: string[];
  usd_per_million?: { input: number; output: number };
  health?: { checked_at: number; latency_ms: number };
  description?: string;
  version?: string;
  url?: string | null;
  streaming?: boolean;
  input_modes?: string[];
  output_modes?: string[];
  skills?: AgentSkill[];
  error?: string;
  instructions?: { path: string; text?: string; truncated?: boolean; error?: string };
}

const PROVIDER_PATTERNS: Array<[RegExp, string]> = [
  [/\bclaude\b|^claude[_-]/i, "Claude"],
  [/\bcodex\b|^codex[_-]/i, "Codex"],
  [/\bcopilot\b|^copilot[_-]/i, "Copilot"],
  [/^(agy|antigravity)([_-]|$)/i, "Antigravity"],
  [/\bgemini\b|^gemini[_-]/i, "Gemini"],
  [/\bhermes\b|^hermes[_-]/i, "Hermes"],
  [/^llm[_-]?council([_-]|$)/i, "LLM Council"],
];

function formatRate(rate: { input: number; output: number }): string {
  if (rate.input === 0 && rate.output === 0) return "Free";
  return `$${rate.input}/$${rate.output} /1M`;
}

export function resolveProvider(agent: Agent): string {
  const explicit = agent.provider?.trim();
  if (explicit) return explicit;
  for (const [pattern, label] of PROVIDER_PATTERNS) {
    if (pattern.test(agent.name)) return label;
  }
  return "Other";
}

function sortAgentsByProvider(agents: Agent[]): Agent[] {
  const grouped = new Map<string, Agent[]>();
  for (const agent of agents) {
    const provider = resolveProvider(agent);
    const list = grouped.get(provider);
    if (list) list.push(agent);
    else grouped.set(provider, [agent]);
  }
  return [...grouped.entries()]
    .sort(([provA, a], [provB, b]) => b.length - a.length || provA.localeCompare(provB))
    .flatMap(([, items]) => items);
}

interface Actions {
  onEdit?: (agent: Agent) => void;
  onTry?: (name: string) => void;
}

export function AgentList({ agents, tasks = [], onToggle, ...actions }: Actions & { agents: Agent[]; tasks?: TaskActivity[]; onToggle?: (name: string, enabled: boolean) => void }) {
  if (agents.length === 0) {
    return <p className="empty-state" role="status">No agents configured yet.</p>;
  }

  const ordered = sortAgentsByProvider(agents);
  const toggleHandler = onToggle ?? setEnabled;

  return (
    <div className="agent-grid agent-grid-compact">
      {ordered.map((agent) => (
        <AgentCard
          {...actions}
          agent={agent}
          onToggle={toggleHandler}
          key={agent.name}
          taskCount={tasks.filter((task) => (task.destination ?? task.source ?? task.agent) === agent.name).length}
        />
      ))}
    </div>
  );
}

async function setEnabled(name: string, enabled: boolean) {
  await request(`/api/agents/${encodeURIComponent(name)}/enabled`, { enabled });
}

function AgentCard({ agent, taskCount, onToggle, onEdit, onTry }: Actions & { agent: Agent; taskCount: number; onToggle: (name: string, enabled: boolean) => void }) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const skills = agent.skills ?? [];
  const active = agent.enabled !== false;
  const status = !active ? "inactive" : agent.reachable ? "reachable" : "unreachable";
  const headingId = `agent-${agent.name.replace(/[^a-zA-Z0-9_-]/g, "-")}`;

  async function toggle() {
    setBusy(true);
    setError("");
    try { await onToggle(agent.name, !active); }
    catch { setError("Could not update this agent. Check your sign-in and registry."); }
    finally { setBusy(false); }
  }

  return (
    <article className={`agent-card${active ? (agent.reachable ? "" : " agent-card-unreachable") : " agent-card-inactive"}`} aria-labelledby={headingId} tabIndex={0} onClick={() => setDetailsOpen(true)} onKeyDown={(event) => { if (event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); setDetailsOpen(true); } }}>
      <header className="agent-card-header">
        <h3 id={headingId}>{agent.name}</h3>
        <button type="button" role="switch" disabled={busy} aria-checked={active} aria-label={`${agent.name} active`} title={active ? "Active, click to deactivate" : "Inactive, click to activate"} className={`ios-toggle${active ? " ios-toggle-on" : ""}`} onClick={(event) => { event.stopPropagation(); void toggle(); }} onKeyDown={(event) => event.stopPropagation()}><span className="ios-toggle-knob" /></button>
        <span className={`agent-status-dot agent-status-${status}`} role="status" aria-live="polite" aria-label={`${agent.name} is ${status}`} title={`${agent.name} is ${status}`} />
      </header>

      <p className="agent-task-count">
        {taskCount} {taskCount === 1 ? "task" : "tasks"}
        {agent.protocol === "acp" && <span className="agent-acp-tag" title="Agent Client Protocol">ACP</span>}
        {!active && <span className="agent-inactive-tag">Inactive</span>}
      </p>
      {active && agent.health && <p className="health-line">
        {agent.reachable ? (agent.protocol === "acp" ? "Local check" : "Card fetch") : "Check failed"} · {agent.health.latency_ms} ms
        {agent.usd_per_million && ` · ${formatRate(agent.usd_per_million)}`}
      </p>}
      {active && !agent.health && agent.usd_per_million && <p className="health-line">
        {formatRate(agent.usd_per_million)}
      </p>}
      {error && <p className="error" role="alert">{error}</p>}
      {detailsOpen && <DetailDialog title={`${agent.name} details`} closeLabel={`Close ${agent.name} details`} onClose={() => setDetailsOpen(false)}>
        <p>Status <span className={`badge ${!active ? "" : agent.reachable ? "badge-ok" : "badge-error"}`}>{!active ? "inactive" : agent.reachable ? "reachable" : "unreachable"}</span></p>
        {active && agent.health && <p className="form-note">
          {agent.protocol === "acp" ? "Local adapter and workspace check" : "A2A card request"} · {agent.health.latency_ms} ms · {new Date(agent.health.checked_at * 1000).toLocaleString()}
        </p>}
        {agent.usd_per_million && <p className="form-note">
          Configured rate: {agent.usd_per_million.input === 0 && agent.usd_per_million.output === 0
            ? "Free ($0 input / $0 output per 1M tokens)"
            : `$${agent.usd_per_million.input} input / $${agent.usd_per_million.output} output per 1M tokens`}
        </p>}
        <div className="bridge-actions">
          {onEdit && <button className="action" onClick={() => { setDetailsOpen(false); onEdit(agent); }}>Edit agent</button>}
          {onTry && active && <button className="action primary" onClick={() => { setDetailsOpen(false); onTry(agent.name); }}>Try prompt</button>}
        </div>
        {agent.description && <p className="agent-description">{agent.description}</p>}
        {agent.configured_url && <dl className="agent-metadata">
          <div><dt>Address</dt><dd><code>{agent.configured_url}</code></dd></div>
          {agent.project && <div><dt>Project</dt><dd><code>{agent.project}</code></dd></div>}
        </dl>}
        {agent.capabilities && agent.capabilities.length > 0 && <section className="agent-skills" aria-label={`${agent.name} capabilities`}><h4>Routing capabilities</h4><div className="skill-list">{agent.capabilities.map((cap) => <span className="skill-chip" key={cap}>{cap}</span>)}</div></section>}
        {!agent.reachable && agent.error && <p className="agent-error" role="alert">Connection issue: {agent.error}</p>}
        {skills.length > 0 && <section className="agent-skills" aria-label={`${agent.name} skills`}><h4>Skills</h4><div className="skill-list">{skills.map((skill) => <span className="skill-chip" key={skill.id}>{skill.name}</span>)}</div></section>}
        {agent.instructions && <section className="agent-instructions" aria-label={`${agent.name} instructions`}><h4>Prompt / AGENTS.md</h4><p><code>{agent.instructions.path}</code></p>{agent.instructions.error ? <p className="agent-error" role="alert">Cannot read: {agent.instructions.error}</p> : <pre className="agent-instructions-text">{agent.instructions.text}{agent.instructions.truncated ? "\n… (truncated)" : ""}</pre>}</section>}
      </DetailDialog>}
    </article>
  );
}
