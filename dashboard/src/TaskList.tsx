import { useEffect, useState } from "react";
import { DetailDialog } from "./DetailDialog";

export interface TaskActivity {
  id: string;
  agent: string;
  kind: string;
  state: string;
  text: string;
  created_at: number;
  updated_at: number;
  source?: string;
  destination?: string;
  details?: {
    project?: string;
    group_id?: string;
    estimated_usd?: number;
    duration_ms?: number;
    tool_calls?: number;
    token_delta?: { input_tokens?: number; output_tokens?: number; total_tokens?: number };
    timeline?: { at: number; event: string; text: string }[];
  };
  usage?: { input_tokens?: number; output_tokens?: number; total_tokens?: number };
}

function CopyButton({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }
  return (
    <button type="button" className="copy-btn" onClick={copy} aria-label={`Copy ${label}`}>
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

export function formatRelativeTime(epochSeconds: number, nowSeconds = Date.now() / 1000): string {
  const secondsAgo = Math.max(0, nowSeconds - epochSeconds);
  if (secondsAgo < 60) return "just now";
  if (secondsAgo < 3600) {
    const mins = Math.floor(secondsAgo / 60);
    return `${mins} ${mins === 1 ? "minute" : "minutes"} ago`;
  }
  if (secondsAgo < 86400) {
    const hrs = Math.floor(secondsAgo / 3600);
    return `${hrs} ${hrs === 1 ? "hour" : "hours"} ago`;
  }

  const date = new Date(epochSeconds * 1000);
  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function formatExactTime(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleString();
}

function taskValue(value: string | undefined, fallback: string): string {
  return value?.trim() || fallback;
}

export function formatCost(usd: number): string {
  if (usd > 0 && usd < 0.0001) return "<$0.0001";
  return usd.toLocaleString("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 4 });
}

export function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const totalSeconds = Math.floor(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}m ${seconds}s`;
}

function tokenSummary(task: TaskActivity): string {
  const { usage, details } = task;
  if (usage?.total_tokens != null) return `${usage.total_tokens.toLocaleString()} tokens`;
  if (usage?.input_tokens != null) return `${usage.input_tokens.toLocaleString()} input tokens`;
  if (usage?.output_tokens != null) return `${usage.output_tokens.toLocaleString()} output tokens`;
  const parts: string[] = [];
  if (details?.tool_calls != null && details.tool_calls > 0) {
    parts.push(`${details.tool_calls} ${details.tool_calls === 1 ? "tool call" : "tool calls"}`);
  }
  if (details?.duration_ms != null && details.duration_ms > 0) {
    parts.push(formatDuration(details.duration_ms));
  }
  if (parts.length > 0) return parts.join(" · ");
  return "Tokens not reported";
}

function TaskDetail({ task }: { task: TaskActivity }) {
  const agent = taskValue(task.agent, "Unavailable");
  const source = taskValue(task.source, agent);
  const destination = taskValue(task.destination, agent);
  const created = new Date(task.created_at * 1000);
  const updated = new Date(task.updated_at * 1000);

  return <div className="task-detail">
    <section className="task-detail-section" aria-label="Task record"><dl className="task-detail-list">
      <div className="task-detail-wide"><dt>Task ID</dt><dd><code>{taskValue(task.id, "Unavailable")}</code>{task.id && <CopyButton value={task.id} label="task ID" />}</dd></div>
      <div className="task-detail-wide"><dt>Log message</dt><dd className="task-detail-message">{taskValue(task.text, "No log message was recorded.")}</dd></div>
      <div><dt>Status</dt><dd><span className={`badge badge-${taskValue(task.state, "unknown")}`}>{taskValue(task.state, "unknown")}</span></dd></div>
      <div><dt>Activity kind</dt><dd><span className="kind-label">{taskValue(task.kind, "Unavailable")}</span></dd></div>
      <div><dt>Handling agent</dt><dd>{agent}</dd></div>
      {task.details?.project && <div><dt>Project</dt><dd>{task.details.project}</dd></div>}
    </dl></section>
    {!!task.details?.timeline?.length && <section className="task-detail-section" aria-label="Execution timeline">
      <h3>Execution timeline</h3>
      <ol className="timeline">{task.details.timeline.map((step, i) =>
        <li key={i}><time>{new Date(step.at * 1000).toLocaleTimeString()}</time>
          <strong>{step.event === "agent_message_chunk" ? "Reply" : step.event.replaceAll("_", " ")}</strong>
          <p>{step.text}</p>
        </li>)}</ol>
    </section>}
    <section className="task-detail-section" aria-label="Token usage"><dl className="task-detail-list">
      <div className="task-detail-wide"><dt>Total tokens</dt><dd>{task.usage?.total_tokens?.toLocaleString() ?? "Not reported"}</dd></div>
      {task.details?.estimated_usd != null && <div className="task-detail-wide"><dt>Estimated cost</dt><dd>{formatCost(task.details.estimated_usd)}</dd></div>}
      {task.details?.token_delta?.total_tokens != null && <div><dt>Last token delta</dt><dd>+{task.details.token_delta.total_tokens.toLocaleString()}</dd></div>}
      {task.details?.tool_calls != null && <div><dt>Tool calls</dt><dd>{task.details.tool_calls}</dd></div>}
      {task.details?.duration_ms != null && <div><dt>Duration</dt><dd>{formatDuration(task.details.duration_ms)}</dd></div>}
      {task.usage && <>
        <div><dt>Input tokens</dt><dd>{task.usage.input_tokens?.toLocaleString() ?? "Not reported"}</dd></div>
        <div><dt>Output tokens</dt><dd>{task.usage.output_tokens?.toLocaleString() ?? "Not reported"}</dd></div>
      </>}
    </dl></section>
    <section className="task-detail-section" aria-label="Participant route"><dl className="task-detail-list">
      <div><dt>Source participant</dt><dd>{source}</dd></div>
      <div><dt>Destination participant</dt><dd>{destination}</dd></div>
      <div className="task-detail-wide"><dt>Route</dt><dd className="task-detail-route" aria-label={`Route from ${source} to ${destination}`}><span className="participant-tag task-detail-route-tag participant-source">{source}</span><span className="task-detail-route-arrow" aria-hidden="true">→</span><span className="participant-tag task-detail-route-tag participant-destination">{destination}</span></dd></div>
    </dl></section>
    <section className="task-detail-section" aria-label="Task timing"><dl className="task-detail-list">
      <div><dt>Created</dt><dd><time dateTime={created.toISOString()}>{formatExactTime(task.created_at)}</time></dd></div>
      <div><dt>Updated</dt><dd><time dateTime={updated.toISOString()}>{formatExactTime(task.updated_at)}</time></dd></div>
    </dl></section>
  </div>;
}

export function truncateTaskText(text: string, maxLength = 140): string {
  const compactText = text.trim().replace(/\s+/g, " ");
  return Array.from(compactText).length > maxLength ? `${Array.from(compactText).slice(0, maxLength).join("")}…` : compactText;
}

export function TaskList({ tasks }: { tasks: TaskActivity[] }) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selectedTask = tasks.find((task) => task.id === selectedId);
  const [visibleCount, setVisibleCount] = useState(10);

  useEffect(() => {
    setVisibleCount((count) => Math.min(Math.max(10, count), tasks.length));
  }, [tasks.length]);

  useEffect(() => {
    const loadMore = () => {
      if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight) {
        setVisibleCount((count) => Math.min(count + 10, tasks.length));
      }
    };

    window.addEventListener("scroll", loadMore);
    return () => window.removeEventListener("scroll", loadMore);
  }, [tasks.length]);

  if (tasks.length === 0) {
    return <p className="empty-state" role="status">No task activity yet. New work will appear here automatically.</p>;
  }

  const visibleTasks = tasks.slice(0, visibleCount);
  const fanOutGroups = new Map<string, TaskActivity[]>();
  for (const task of tasks) {
    const gid = task.details?.group_id;
    if (!gid) continue;
    const list = fanOutGroups.get(gid) ?? [];
    list.push(task);
    fanOutGroups.set(gid, list);
  }
  const sharedGroups = Array.from(fanOutGroups.entries()).filter(([, items]) => items.length >= 2);

  return (
    <div className="table-scroll">
    {sharedGroups.length > 0 && (
      <section className="fanout-groups" aria-label="Parallel fan-out comparisons">
        {sharedGroups.map(([gid, items]) => (
          <div key={gid} className="fanout-group" data-group-id={gid}>
            <div className="section-heading">
              <h3>Fan-out {gid.slice(0, 8)}</h3>
              <span className="item-count">{items.length} agents</span>
            </div>
            <div className="fanout-grid" style={{ display: "grid", gap: "0.75rem", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))" }}>
              {items.map((item) => (
                <article key={item.id} className="glass-panel" aria-label={`${item.agent} fan-out result`}>
                  <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem" }}>
                    <strong>{item.agent}</strong>
                    <span className={`badge badge-${item.state}`}>{item.state}</span>
                  </header>
                  <p className="task-text">{truncateTaskText(item.text || "No details yet", 200)}</p>
                </article>
              ))}
            </div>
          </div>
        ))}
      </section>
    )}
    <table className="data-table task-table">
      <caption className="sr-only">Recent A2A task activity, with task logs and metadata</caption>
      <thead>
        <tr>
          <th scope="col">Task log</th>
          <th scope="col">Metadata</th>
        </tr>
      </thead>
      <tbody>
        {visibleTasks.map((task) => {
          const source = task.source ?? task.agent;
          const destination = task.destination ?? task.agent;
          const detail = task.text.trim();
          const preview = truncateTaskText(detail);
          const hasMoreDetail = preview !== detail;

          return <tr className="task-row" key={task.id}>
            <th className="task-log" scope="row">
              <code title={task.id} aria-label={`Full task ID: ${task.id}`}>{task.id.slice(0, 8)}</code>
              {detail ? <span className="task-text">{preview}</span> : <span className="muted">No details yet</span>}
              <button type="button" className="detail-trigger" aria-label={`View full task details for ${task.id}`} onClick={() => setSelectedId(task.id)}>{hasMoreDetail ? "… view more" : "view details"}</button>
            </th>
            <td className="task-meta" data-label="Metadata">
              <div className="task-status">
                <span className={`badge badge-${task.state}`}>{task.state}</span>
                <span className={task.usage || task.details?.tool_calls || task.details?.duration_ms ? "task-tokens" : "task-tokens muted"}>{tokenSummary(task)}</span>
              </div>
              <div className="task-route" aria-label={source === destination ? `Participant: ${source}` : `Route from ${source} to ${destination}`}>
                <span className="participant-route">
                  <span className="participant-tag participant-source">{source}</span>
                  {source !== destination && <span className="participant-route-arrow">
                    <span className="participant-arrow" aria-hidden="true">→</span>
                    <span className="sr-only">to</span>
                  </span>}
                  {source !== destination && <span className="participant-tag participant-destination">{destination}</span>}
                </span>
              </div>
              <div className="task-activity"><span className="kind-label">{task.kind}</span></div>
              <div className="task-updated">
                <time dateTime={new Date(task.updated_at * 1000).toISOString()} title={formatExactTime(task.updated_at)}>
                  {formatRelativeTime(task.updated_at)}
                </time>
              </div>
            </td>
          </tr>;
        })}
      </tbody>
    </table>
    {selectedTask && <DetailDialog title={`Task ${selectedTask.id} details`} closeLabel="Close task details" onClose={() => setSelectedId(null)}><TaskDetail task={selectedTask} /></DetailDialog>}
    </div>
  );
}
