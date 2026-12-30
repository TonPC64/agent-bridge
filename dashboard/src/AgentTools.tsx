import { useEffect, useState, type FormEvent } from "react";
import type { Agent } from "./AgentList";
import { DetailDialog } from "./DetailDialog";
import type { TaskActivity } from "./TaskList";

export async function request<T>(path: string, body?: object): Promise<T> {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { "Content-Type": "application/json", "X-Agent-Bridge": "1" },
    body: body && JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check the fields and try again.");
  return data;
}

interface Settings {
  name: string;
  url: string;
  cwd?: string;
  provider?: string;
  project?: string;
  description?: string;
  role_instructions?: string;
  capabilities?: string[];
  usd_per_million?: { input: number; output: number };
}

interface RecordData {
  agent: Settings;
  revision?: string;
  has_headers?: boolean;
  has_file?: boolean;
}

const adapters = ["codex", "claude", "copilot", "agy"];
const path = "/api/manage/agent";

export function AgentEditor({ agent, onClose, onDemo }: {
  agent?: Agent;
  onClose: () => void;
  onDemo?: (original?: Agent, updated?: Agent) => void;
}) {
  const [record, setRecord] = useState<RecordData>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [remove, setRemove] = useState(false);
  const [local, setLocal] = useState(agent?.protocol === "acp");

  useEffect(() => {
    if (onDemo) {
      setRecord({ agent: agent ? {
        ...agent, url: agent.configured_url, cwd: agent.cwd ?? "~/projects/example",
        role_instructions: agent.instructions?.text,
      } : { name: "", url: "" } });
      return;
    }
    let active = true;
    request<RecordData>(agent ? path + "?name=" + encodeURIComponent(agent.name) : path)
      .then(data => { if (active) setRecord(data); })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [agent, onDemo]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (remove) return;
    const fields = new FormData(event.currentTarget);
    const get = (key: string) => String(fields.get(key) ?? "").trim();
    const input = get("input"), output = get("output");
    if (!!input !== !!output) return setError("Enter both rates or leave both blank.");
    void save({
      name: get("name"), url: get("url"), provider: get("provider"), project: get("project"),
      capabilities: [...new Set(get("roles").split(",").map(s => s.trim()).filter(Boolean))],
      usd_per_million: input ? { input: Number(input), output: Number(output) } : undefined,
      ...(local && { cwd: get("cwd"), description: get("description"), role_instructions: get("instructions") }),
    });
  }

  async function save(settings: Settings | null) {
    if (busy || !record) return;
    setBusy(true);
    setError("");
    try {
      if (onDemo) {
        onDemo(agent, settings ? {
          ...agent, ...settings, configured_url: settings.url, protocol: local ? "acp" : undefined,
          reachable: agent?.reachable ?? true,
          description: local ? settings.description : agent?.description,
          instructions: local ? (settings.role_instructions ? { path: "Dashboard role", text: settings.role_instructions } : undefined) : agent?.instructions,
          skills: local ? settings.capabilities?.map(name => ({ name, id: name, description: name, tags: [name], examples: [] })) : agent?.skills,
        } : undefined);
      } else {
        await request(path, { original: agent?.name, revision: record.revision, agent: settings });
      }
      onClose();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const values = record?.agent;
  const custom = values?.url === "acp://custom";
  return <DetailDialog title={agent ? "Edit agent" : "Add agent"} closeLabel="Close editor" onClose={onClose}>
    {!values && !error && <p role="status">Loading settings…</p>}
    {values && <form className="bridge-form" onSubmit={submit}>
      {onDemo && <p className="form-note">Demo changes last until you refresh. Use sample data only.</p>}
      {!agent && <label>Connection<select onChange={e => setLocal(e.target.value === "acp")}>
        <option value="a2a">Remote · A2A</option><option value="acp">Local · ACP</option>
      </select></label>}
      <label>Agent name<input name="name" required maxLength={128} defaultValue={values.name} /></label>
      {local ? <>
        <div className="field-pair">
          <label>ACP adapter<select name="url" defaultValue={values.url || "acp://codex"}>
            {(custom ? ["custom"] : adapters).map(a => <option key={a} value={"acp://" + a}>{a}</option>)}
          </select></label>
          <label>Working directory<input name="cwd" required placeholder="~/projects/example" defaultValue={values.cwd} /></label>
        </div>
        <label>Role description<input name="description" defaultValue={values.description} placeholder="Reviews changes for correctness" /></label>
        <label>Role instructions<textarea name="instructions" rows={5} maxLength={20000} defaultValue={values.role_instructions}
          placeholder="Describe what the agent should do in a new session." /></label>
        {record?.has_file && <p className="form-note">Leave the instructions blank to use the existing file. An override applies to new sessions and leaves the file intact.</p>}
      </> : <>
        <label>A2A base URL<input type="url" name="url" required readOnly={record?.has_headers} defaultValue={values.url} placeholder="https://agent.example.org" /></label>
        {record?.has_headers && <p className="form-note">This URL uses saved headers. Change the address and headers together in the registry file.</p>}
      </>}
      <div className="field-pair">
        <label>Provider<input name="provider" defaultValue={values.provider} /></label>
        <label>Project<input name="project" defaultValue={values.project} /></label>
      </div>
      <label>Routing capabilities<input name="roles" defaultValue={values.capabilities?.join(", ")} placeholder="review, plan" /></label>
      <p className="form-note">Comma-separated capabilities opt this agent into automatic routing for the project.</p>
      <div className="field-pair">
        {(["input", "output"] as const).map(side => <label key={side}>{side === "input" ? "Input" : "Output"} USD / 1M tokens
          <input type="number" min="0" max="1000000000" step="any" name={side} defaultValue={values.usd_per_million?.[side]} placeholder="Optional" />
        </label>)}
      </div>
      {remove && <p className="form-note" role="alert">Remove {agent?.name} from the registry? Task history and instruction files will remain.</p>}
      <div className="bridge-actions">
        {agent && <button type="button" className="action danger" disabled={busy} onClick={() => setRemove(!remove)}>{remove ? "Keep agent" : "Remove…"}</button>}
        {remove
          ? <button type="button" className="action danger" disabled={busy} onClick={() => void save(null)}>Confirm removal</button>
          : <button type="submit" className="action primary" disabled={busy}>{busy ? "Saving…" : agent ? "Save changes" : "Create agent"}</button>}
      </div>
    </form>}
    {error && <p className="error" role="alert">{error}</p>}
  </DetailDialog>;
}

type Reply = Pick<TaskActivity, "state" | "text" | "usage"> & { activity_id?: string; task_id?: string };

export function Playground({ agents, tasks, initial, demo, onClose }: {
  agents: Agent[]; tasks: TaskActivity[]; initial: string; demo: boolean; onClose: () => void;
}) {
  const available = agents.filter(agent => agent.enabled !== false);
  const [name, setName] = useState(initial || available[0]?.name || "");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [reply, setReply] = useState<Reply>();
  const [error, setError] = useState("");
  const [ready, setReady] = useState(demo);
  useEffect(() => {
    if (!demo) request(path).then(() => setReady(true)).catch(err => setError(err.message));
  }, [demo]);
  const selected = available.find(agent => agent.name === name);
  const activity = tasks.find(task => task.id === reply?.activity_id);
  const result = reply && ["working", "input_required"].includes(reply.state) && activity ? activity : reply;

  async function send(e: FormEvent) {
    e.preventDefault();
    if (!ready || !message.trim() || !selected || busy) return;
    setBusy(true);
    setReply(undefined);
    setError("");
    try {
      setReply(demo ? { state: "simulated", text: name + ' received “' + message + '” in this preview. No agent ran.' }
        : await request<Reply>("/api/manage/prompt", { agent: name, message }));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return <DetailDialog title="Playground" closeLabel="Close playground" onClose={onClose}>
    <form className="bridge-form" onSubmit={send}>
      <label>Send to<select disabled={!ready || busy} value={selected ? name : ""} onChange={e => { setName(e.target.value); setReply(undefined); if (ready) setError(""); }}>
        {!selected && <option value="">Select an enabled agent</option>}
        {available.map(a => <option key={a.name} value={a.name}>{a.name} · {a.protocol === "acp" ? "ACP" : "A2A"}</option>)}
      </select></label>
      <label>Prompt<textarea required rows={5} value={message} maxLength={20000} disabled={!ready || busy} placeholder="What can you help with?" onChange={e => setMessage(e.target.value)} /></label>
      <p className="form-note">{demo ? "Simulated reply. Nothing leaves this page." : "Starts a new task with the agent’s real permissions. It may use tools and incur costs. Replies appear in task history."}</p>
      <button className="action primary" disabled={!ready || busy || !selected || !message.trim()}>{busy ? "Waiting for reply…" : "Send prompt"}</button>
    </form>
    {error && <p className="error" role="alert">{error}</p>}
    {result && <section className="task-detail-section" aria-live="polite">
      <h3>Reply · {result.state.replaceAll("_", " ")}</h3>
      <p className="dialog-task-text task-detail-message">{result.text || "No text returned."}</p>
      {result.usage?.total_tokens != null && <p className="form-note">{result.usage.total_tokens.toLocaleString()} tokens</p>}
      {reply?.task_id && <p className="form-note">Task {reply.task_id}</p>}
      {result.state === "input_required" && selected?.protocol === "acp" && <p>Close the playground to review the request under ACP sessions.</p>}
    </section>}
  </DetailDialog>;
}
