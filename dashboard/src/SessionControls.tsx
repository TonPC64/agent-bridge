import { useEffect, useState } from "react";

interface Session {
  agent: string;
  context_id: string;
  request_id: string;
  task_id: string;
  title: string;
  state: string;
  pending: number;
}

interface PersistedSession {
  context_id: string;
  agent: string;
  cwd: string;
  last_state: string;
  last_task_id: string | null;
  summary: string;
  updated_at: number;
  live: number;
}

interface PausedWorkflow {
  workflow_id: string;
  updated_at: number;
}

function CopyIdButton({ value, label }: { value: string; label: string }) {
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

const endpoint = "/api/acp/sessions";
const historyEndpoint = "/api/acp/sessions/history";
const workflowsEndpoint = "/api/workflows";

export function SessionControls() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [history, setHistory] = useState<PersistedSession[]>([]);
  const [workflows, setWorkflows] = useState<PausedWorkflow[]>([]);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState("");
  const [sending, setSending] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const response = await fetch(endpoint, { signal: controller.signal, cache: "no-store" });
        if (!response.ok) throw new Error();
        const data = await response.json();
        setSessions(data.sessions ?? []);
        const [historyResp, wfResp] = await Promise.all([
          fetch(historyEndpoint, { signal: controller.signal, cache: "no-store" }).catch(() => null),
          fetch(workflowsEndpoint, { signal: controller.signal, cache: "no-store" }).catch(() => null),
        ]);
        if (historyResp?.ok) {
          const histData = await historyResp.json();
          setHistory(Array.isArray(histData.history) ? histData.history : []);
        }
        if (wfResp?.ok) {
          const wfData = await wfResp.json();
          setWorkflows(Array.isArray(wfData.workflows) ? wfData.workflows : []);
        }
        setOffline(false);
      } catch {
        if (!controller.signal.aborted) setOffline(true);
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 1500);
    }
    poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, []);

  async function decide(id: string, decision: string) {
    setSending(id);
    setError("");
    try {
      const response = await fetch(`${endpoint}/${id}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-ACP-Control": "1" },
        body: JSON.stringify({ decision }),
      });
      if (response.status === 409) setError("This request expired or was already answered.");
      else if (!response.ok) throw new Error();
      setSessions((items) => items.map((s) => s.request_id === id ? { ...s, pending: 1 } : s));
    } catch {
      setError("Could not confirm the decision. Check your login and the current request.");
    } finally {
      setSending("");
    }
  }

  const liveIds = new Set(sessions.map((s) => s.context_id));
  const recent = history.filter((item) => !item.live && !liveIds.has(item.context_id));

  if (!sessions.length && !recent.length && !workflows.length && !offline && !error) return null;
  return <section className="glass-panel" aria-label="ACP sessions">
    <div className="section-heading"><h2>ACP sessions</h2><span className="item-count">{sessions.length} open</span></div>
    {(offline || error) && <p className="error" role="alert">{offline ? "Session updates unavailable. Check your login." : error}</p>}
    {sessions.map(({ request_id: id, agent, context_id, task_id, state, title, pending }) => {
      const review = state === "input_required";
      return <article key={id} className="session-row" aria-label={`${agent} session`}>
        <div>
          <h3>{agent} <span className={`badge badge-${state}`}>{review ? "Needs approval" : state}</span></h3>
          {review && <p>{title}</p>}
          <details><summary>Task {task_id.slice(0, 8)} · Session details</summary>
            Task ID <code>{task_id}</code> <CopyIdButton value={task_id} label="task ID" /><br />Resume with context ID <code>{context_id}</code> <CopyIdButton value={context_id} label="context ID" />
          </details>
        </div>
        <fieldset disabled={offline || !!sending || !!pending} aria-label="Session actions">
          {pending || sending === id ? <span role="status">Sending…</span> : <>
            {review && <>
              <button className="allow" onClick={() => decide(id, "allow_once")}>Allow once</button>
              <button onClick={() => decide(id, "allow_read_10m")}>Allow read (10m)</button>
              <button onClick={() => decide(id, "reject_once")}>Reject once</button>
            </>}
            <button onClick={() => decide(id, "revoke_grants")}>Revoke grants</button>
            <button onClick={() => decide(id, "close")}>Close session</button>
          </>}
        </fieldset>
      </article>;
    })}
    {workflows.length > 0 && <details className="recent-sessions">
      <summary>Paused workflows ({workflows.length})</summary>
      {workflows.slice(0, 10).map((wf) => <article key={wf.workflow_id} className="session-row" aria-label="Paused workflow">
        <div>
          <h3>Workflow <code>{wf.workflow_id.slice(0, 12)}</code> <CopyIdButton value={wf.workflow_id} label="workflow ID" /></h3>
          <small>Updated {new Date(wf.updated_at * 1000).toLocaleString()}</small>
        </div>
      </article>)}
    </details>}
    {recent.length > 0 && <details className="recent-sessions">
      <summary>Recent persisted sessions ({recent.length})</summary>
      {recent.slice(0, 10).map((item) => <article key={item.context_id} className="session-row" aria-label={`${item.agent} previous session`}>
        <div>
          <h3>{item.agent} <span className="badge badge-unknown">{item.last_state}</span></h3>
          {item.summary && <p>{item.summary}</p>}
          <small>Context <code>{item.context_id.slice(0, 12)}</code>{item.cwd ? ` · ${item.cwd}` : ""}</small>
        </div>
      </article>)}
    </details>}
  </section>;
}
