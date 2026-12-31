import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ActivityOverview } from "./ActivityOverview";
import { SessionControls } from "./SessionControls";
import { TaskList } from "./TaskList";
import { mockTasks } from "./mockDashboardData";

afterEach(() => vi.unstubAllGlobals());

it("groups only recent usage and shows coverage separately from cost", () => {
  const task = { ...mockTasks[0], usage: { total_tokens: 45 }, details: { project: "Bridge", estimated_usd: 0.25 } };
  const unknown = { ...task, id: "other", usage: undefined, details: { project: "Web" } };
  render(<ActivityOverview tasks={[task, unknown, { ...task, id: "old", created_at: 0 }]} />);
  const usage = within(screen.getByRole("region", { name: "Usage and cost" }));
  expect(usage.getByText(task.destination!)).toBeInTheDocument();
  const total = usage.getByText("Total").closest("tr");
  expect(total).toHaveTextContent("2 tasks");
  expect(total).toHaveTextContent("45");
  expect(total).toHaveTextContent("$0.25");
  expect(total).toHaveTextContent("1 priced");
  fireEvent.change(usage.getByLabelText("Breakdown"), { target: { value: "Project" } });
  expect(usage.getByText("Web").closest("tr")).toHaveTextContent("0 reported");
  expect(usage.getByText("Bridge").closest("tr")).toHaveTextContent("$0.25");
  fireEvent.change(usage.getByLabelText("Breakdown"), { target: { value: "Day" } });
  expect(usage.getByText(/^\d{4}-\d{2}-\d{2}$/).closest("tr")).toHaveTextContent("2 tasks");
});

it("updates the open timeline as steps arrive", () => {
  const { rerender } = render(<TaskList tasks={[mockTasks[0]]} />);
  fireEvent.click(screen.getByRole("button", { name: /View full task/ }));
  expect(screen.getByLabelText("Execution timeline")).toHaveTextContent("Read checklist");
  expect(screen.getByText("Estimated cost")).toBeInTheDocument();
  const details = { timeline: [{ event: "tool_call", at: 1, text: "Running checks" }] };
  rerender(<TaskList tasks={[{ ...mockTasks[0], details }]} />);
  expect(screen.getByLabelText("Execution timeline")).toHaveTextContent("Running checks");
});

it.each([
  ["Allow once", "allow_once"],
  ["Allow read (10m)", "allow_read_10m"],
  ["Reject once", "reject_once"],
  ["Revoke grants", "revoke_grants"],
  ["Close session", "close"],
])(
  "submits %s against a specific request and handles stale decisions", async (name, decision) => {
    const session = { request_id: "one", task_id: "task", state: "input_required", agent: "local", title: "Read docs" };
    const fetch = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return Promise.resolve(new Response(null, { status: 409 }));
      if (url === "/api/acp/sessions/history") return Promise.resolve(Response.json({ history: [] }));
      return Promise.resolve(Response.json({ sessions: [session] }));
    });
    vi.stubGlobal("fetch", fetch);
    render(<SessionControls />);
    fireEvent.click(await screen.findByRole("button", { name }));
    expect(screen.getByText("Read docs")).toBeInTheDocument();
    expect(fetch).toHaveBeenLastCalledWith("/api/acp/sessions/one", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({ "X-ACP-Control": "1" }), body: JSON.stringify({ decision }),
    }));
    expect(await screen.findByRole("alert")).toHaveTextContent("expired");
    expect(screen.queryByRole("button", { name })).toBeNull();
  },
);

it("shows recent persisted sessions when no live session is open", async () => {
  const history = [{
    context_id: "ctx-abcdef123456",
    agent: "codex_local",
    cwd: "/tmp/repo",
    last_state: "completed",
    last_task_id: "task-1",
    summary: "Reviewed patch",
    updated_at: 100,
    live: 0,
  }];
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) =>
    Promise.resolve(Response.json(url === "/api/acp/sessions/history" ? { history } : { sessions: [] }))
  ));
  render(<SessionControls />);
  expect(await screen.findByText("Recent persisted sessions (1)")).toBeInTheDocument();
  expect(screen.getByText("Reviewed patch")).toBeInTheDocument();
});
