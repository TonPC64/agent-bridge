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

const endpoint = "/api/acp/sessions";

export function SessionControls() {
  const [sessions, setSessions] = useState<Session[]>([]);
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
        setSessions((await response.json()).sessions);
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

  if (!sessions.length && !offline && !error) return null;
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
            Task ID <code>{task_id}</code><br />Resume with context ID <code>{context_id}</code>
          </details>
        </div>
        <fieldset disabled={offline || !!sending || !!pending} aria-label="Session actions">
          {pending || sending === id ? <span role="status">Sending…</span> : <>
            {review && <>
              <button className="allow" onClick={() => decide(id, "allow_once")}>Allow once</button>
              <button onClick={() => decide(id, "reject_once")}>Reject once</button>
            </>}
            <button onClick={() => decide(id, "close")}>Close session</button>
          </>}
        </fieldset>
      </article>;
    })}
  </section>;
}
