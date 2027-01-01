import { useEffect, useState } from "react";
import { ActivityOverview } from "./ActivityOverview";
import { AgentList, type Agent } from "./AgentList";
import { AgentEditor, Playground, request } from "./AgentTools";
import { mockAgents, mockTasks } from "./mockDashboardData";
import { SessionControls } from "./SessionControls";
import { TaskList, type TaskActivity } from "./TaskList";
import { useEventSource } from "./useEventSource";

const involves = (task: TaskActivity, name: string) => [task.agent, task.source, task.destination].includes(name);

function AgentFilter({ names, value, onChange }: { names: string[]; value: string; onChange: (value: string) => void }) {
  return <label className="agent-filter">Agent <select value={value} onChange={(event) => onChange(event.target.value)}>
    <option value="">All agents</option>
    {names.map((name) => <option key={name} value={name}>{name}</option>)}
  </select></label>;
}

export default function App() {
  const [showJumpToTop, setShowJumpToTop] = useState(false);
  const [agentFilter, setAgentFilter] = useState("");
  const [agentScope, setAgentScope] = useState<"all" | "acp" | "a2a" | "unreachable">("all");
  const [agentQuery, setAgentQuery] = useState("");
  const [demoAgents, setDemoAgents] = useState<Agent[]>(() => mockAgents.map((agent, i) => ({
    ...agent, health: { checked_at: Date.now() / 1000, latency_ms: [109, 42, 68, 2, 1][i] },
  })));
  const [editor, setEditor] = useState<Agent | "add">();
  const [playground, setPlayground] = useState<string>();
  const [checking, setChecking] = useState(false);
  const [healthError, setHealthError] = useState("");
  const useMockData = import.meta.env.VITE_USE_MOCK_DATA === "true";
  const agents = useEventSource<{ agents: Agent[] }>("/api/agents/events", "agents", useMockData ? { agents: demoAgents } : undefined);
  const tasks = useEventSource<{ tasks: TaskActivity[] }>("/api/tasks/events", "tasks", useMockData ? { tasks: mockTasks } : undefined);
  const reconnecting = Boolean(agents.error || tasks.error);
  const agentItems = useMockData ? demoAgents : agents.data?.agents;
  const checked = Math.max(0, ...(agentItems ?? []).map(a => a.enabled === false ? 0 : a.health?.checked_at ?? 0));
  const agentsLoading = agents.data === null && !agents.error;
  const tasksLoading = tasks.data === null && !tasks.error;
  const allTasks = tasks.data?.tasks ?? [];
  const filterNames = [...new Set([...(agentItems ?? []).map((agent) => agent.name), ...allTasks.flatMap((task) => [task.agent, task.source, task.destination])])]
    .filter((name): name is string => Boolean(name)).sort((a, b) => a.localeCompare(b));
  const visibleTasks = agentFilter ? allTasks.filter((task) => involves(task, agentFilter)) : allTasks;
  const normalizedQuery = agentQuery.trim().toLowerCase();
  const visibleAgents = (agentItems ?? []).filter((agent) => {
    if (agentScope === "acp" && agent.protocol !== "acp") return false;
    if (agentScope === "a2a" && agent.protocol === "acp") return false;
    if (agentScope === "unreachable" && (agent.enabled === false || agent.reachable)) return false;
    if (!normalizedQuery) return true;
    return [agent.name, agent.description ?? "", agent.project ?? "", ...(agent.capabilities ?? [])]
      .some((field) => field.toLowerCase().includes(normalizedQuery));
  });
  const filter = <AgentFilter names={filterNames} value={agentFilter} onChange={setAgentFilter} />;

  async function refresh() {
    setChecking(true);
    setHealthError("");
    try {
      if (useMockData) setDemoAgents(list => list.map(a => ({
        ...a, health: { checked_at: Date.now() / 1000, latency_ms: a.health?.latency_ms ?? 34 },
      })));
      else await request("/api/agents/refresh", {});
    } catch { setHealthError("Health check failed. Check your dashboard connection."); }
    finally { setChecking(false); }
  }

  function updateDemo(previous?: Agent, next?: Agent) {
    const rest = demoAgents.filter(a => a.name !== previous?.name);
    if (next && rest.some(a => a.name === next.name)) throw new Error("An agent already uses this name.");
    setDemoAgents(next ? [...rest, next] : rest);
  }

  useEffect(() => {
    const updateJumpToTop = () => setShowJumpToTop(window.scrollY > 300);
    updateJumpToTop();
    window.addEventListener("scroll", updateJumpToTop, { passive: true });
    return () => window.removeEventListener("scroll", updateJumpToTop);
  }, []);

  return (
    <main className="dashboard-shell">
      <header className="dashboard-header">
        <div>
          <p className="eyebrow">Live operations</p>
          <div className="dashboard-title">
            <img src={`${import.meta.env.BASE_URL}favicon.svg`} alt="" width="56" height="56" />
            <h1>Agent Bridge</h1>
          </div>
          <p className="lede">A clear view of your connected agents and the work moving between them.</p>
        </div>
        <div className="bridge-actions">
          <a className="docs-link" href={import.meta.env.BASE_URL + "docs/"}>Docs</a>
          <p className={`live-indicator${reconnecting ? " reconnecting" : ""}`}><span aria-hidden="true" />{reconnecting ? "Reconnecting" : useMockData ? "Mock data" : "Live updates"}</p>
        </div>
      </header>

      {!useMockData && agentItems && agentItems.length > 0 && <SessionControls />}

      <section className="glass-panel" aria-labelledby="agents-heading" aria-busy={agentsLoading}>
        <div className="section-heading agent-heading">
          <div>
            <p className="eyebrow">Directory</p>
            <h2 id="agents-heading">Agents</h2>
            {checked > 0 && <p className="health-line">Last check · {new Date(checked * 1000).toLocaleTimeString()}</p>}
          </div>
          {agentItems && <div className="bridge-actions">
            <span className="item-count" role="status">{agentItems.filter(a => a.enabled !== false && a.reachable).length} ready · {agentItems.length} configured</span>
            <button className="action" disabled={checking || !agentItems.some(a => a.enabled !== false)} onClick={refresh}>{checking ? "Checking…" : "Check health"}</button>
            <button className="action" disabled={!agentItems.some(a => a.enabled !== false)} onClick={() => setPlayground("")}>Playground</button>
            <button className="action primary" onClick={() => setEditor("add")}>+ Add agent</button>
          </div>}
        </div>
        {healthError && <p className="error" role="alert">{healthError}</p>}
        {agents.error && <p className="error" role="alert">{agents.error}</p>}
        {agentItems && agentItems.length > 0 && <div className="agent-filter-bar" role="region" aria-label="Filter agents">
          <div className="agent-filter-chips" role="group" aria-label="Agent type">
            {(["all", "acp", "a2a", "unreachable"] as const).map((scope) => (
              <button
                key={scope}
                type="button"
                className={`filter-chip${agentScope === scope ? " filter-chip-active" : ""}`}
                aria-pressed={agentScope === scope}
                onClick={() => setAgentScope(scope)}
              >
                {scope === "all" ? "All" : scope === "unreachable" ? "Unreachable" : scope.toUpperCase()}
              </button>
            ))}
          </div>
          <input
            type="search"
            className="agent-search"
            aria-label="Search agents"
            placeholder="Search name, project, capability…"
            value={agentQuery}
            onChange={(event) => setAgentQuery(event.target.value)}
          />
        </div>}
        {agentsLoading ? <p className="loading-state" role="status" aria-label="Loading agents">Loading agents<span aria-hidden="true">…</span></p> : agentItems && <AgentList onEdit={setEditor} onTry={setPlayground} agents={visibleAgents} tasks={tasks.data?.tasks} onToggle={useMockData ? (name, enabled) => setDemoAgents((list) => list.map((agent) => agent.name === name ? { ...agent, enabled } : agent)) : undefined} />}
      </section>

      <section className="glass-panel" aria-labelledby="overview-heading" aria-busy={tasksLoading}>
        <div className="section-heading">
          <div>
            <p className="eyebrow">Recent activity</p>
            <h2 id="overview-heading">Activity overview</h2>
          </div>
          {filter}
        </div>
        {tasksLoading ? <p className="loading-state" role="status" aria-label="Loading activity overview">Loading activity overview<span aria-hidden="true">…</span></p> : tasks.data ? <ActivityOverview tasks={visibleTasks} /> : <p className="muted">Activity overview unavailable.</p>}
      </section>

      <section className="glass-panel" aria-labelledby="tasks-heading" aria-busy={tasksLoading}>
        <div className="section-heading">
          <div>
            <p className="eyebrow">Rolling history</p>
            <h2 id="tasks-heading">Task activity</h2>
          </div>
          <div className="section-tools">{filter}{tasks.data && <span className="item-count">{visibleTasks.length}{agentFilter ? ` of ${allTasks.length}` : ""} recent</span>}</div>
        </div>
        {tasks.error && <p className="error" role="alert">{tasks.error}</p>}
        {tasksLoading ? <p className="loading-state" role="status" aria-label="Loading task activity">Loading task activity<span aria-hidden="true">…</span></p> : tasks.data && <TaskList tasks={visibleTasks} />}
      </section>
      {editor && <AgentEditor agent={editor === "add" ? undefined : editor} onDemo={useMockData ? updateDemo : undefined} onClose={() => setEditor(undefined)} />}
      {playground !== undefined && <Playground initial={playground} agents={agentItems ?? []} tasks={allTasks} demo={useMockData} onClose={() => setPlayground(undefined)} />}
      {showJumpToTop && <button className="jump-to-top" type="button" aria-label="Jump to top" onClick={() => window.scrollTo({ top: 0, behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" })}>↑</button>}
    </main>
  );
}
