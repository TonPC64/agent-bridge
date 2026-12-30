import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";
import { AgentEditor, Playground } from "./AgentTools";
import { ActivityOverview } from "./ActivityOverview";
import { mockAgents, mockTasks } from "./mockDashboardData";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const fill = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

it("edits a local role, tries a sample prompt and confirms removal entirely in the demo", async () => {
  vi.stubEnv("VITE_USE_MOCK_DATA", "true");
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<App />);
  click("+ Add agent");
  fill("Connection", "acp");
  fill("Agent name", "Tester");
  fill("Working directory", "~/projects/example");
  fill("Role instructions", "Check the examples.");
  click("Create agent");
  fireEvent.click(screen.getByRole("heading", { name: "Tester" }));
  expect(screen.getByText("Check the examples.")).toBeVisible();
  click("Edit agent");
  fill("Agent name", "Reviewer");
  click("Save changes");
  fireEvent.click(screen.getByRole("heading", { name: "Reviewer" }));
  click("Try prompt");
  fill("Prompt", "Review this");
  click("Send prompt");
  expect(await screen.findByText(/Reviewer received/)).toBeVisible();
  click("Close playground");
  fireEvent.click(screen.getByRole("heading", { name: "Reviewer" }));
  click("Edit agent");
  click("Remove…");
  expect(screen.getByRole("heading", { name: "Reviewer" })).toBeVisible();
  click("Confirm removal");
  expect(screen.queryByRole("heading", { name: "Reviewer" })).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("preserves a protected connection and reports a conflicting edit", async () => {
  const agent = { name: "Remote", url: "https://example.org" };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ agent, revision: "1", has_headers: true }))
    .mockResolvedValueOnce(Response.json({ detail: "Registry changed." }, { status: 409 }));
  vi.stubGlobal("fetch", fetch);
  render(<AgentEditor agent={{ ...mockAgents[0], name: agent.name }} onClose={vi.fn()} />);
  expect(await screen.findByLabelText("A2A base URL")).toHaveAttribute("readonly");
  fill("Agent name", "New");
  click("Save changes");
  expect(await screen.findByRole("alert")).toHaveTextContent("Registry changed.");
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toMatchObject({
    original: "Remote", revision: "1", agent: { name: "New", url: agent.url },
  });
});

it("sends one live prompt to the selected enabled agent and shows the reply", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({}))
    .mockResolvedValueOnce(Response.json({ state: "completed", text: "Reply text", usage: { total_tokens: 11 } }));
  vi.stubGlobal("fetch", fetch);
  render(<Playground agents={mockAgents} tasks={[]} initial="Code reviewer" demo={false} onClose={vi.fn()} />);
  expect(screen.queryByRole("option", { name: /Docs writer/ })).toBeNull();
  await waitFor(() => expect(screen.getByLabelText("Prompt")).toBeEnabled());
  fill("Prompt", "Review");
  const send = await screen.findByRole("button", { name: "Send prompt" });
  fireEvent.click(send);
  expect(await screen.findByText("Reply text")).toBeVisible();
  expect(screen.getByText("11 tokens")).toBeVisible();
  expect(fetch).toHaveBeenLastCalledWith("/api/manage/prompt", expect.objectContaining({
    headers: expect.objectContaining({ "X-Agent-Bridge": "1" }),
    body: JSON.stringify({ agent: "Code reviewer", message: "Review" }),
  }));
});

it("counts finished tasks without tokens and excludes work in progress from success and duration", () => {
  const now = Math.floor(Date.now() / 1000);
  render(<ActivityOverview tasks={["completed", "failed", "working"].map((state, i) => ({
    ...mockTasks[0], state, id: state, created_at: now - 2 * (i + 1), updated_at: now, usage: undefined, details: undefined,
  }))} />);
  const total = screen.getByText("Total").closest("tr");
  expect(total).toHaveTextContent("50%");
  expect(total).toHaveTextContent("3.0 s");
  expect(total).toHaveTextContent("0 reported");
});
