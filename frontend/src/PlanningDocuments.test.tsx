// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PlanningDocuments } from "./PlanningDocuments";
import {
  api,
  type AgentRun,
  type EngineRun,
  type JiraPlan,
  type PlanningCatalog,
  type PlanningDocument,
  type PlanningDocumentKind,
  type PlanningSettings,
  type WriteJob,
} from "./api/client";

const GENERAL: PlanningSettings = { profile: "general", kinds: [], methodology: "sfp", max_block_hours: null };
const KINDS: PlanningDocumentKind[] = [
  "lean_canvas", "brd", "frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan", "jira_register",
];
const SOFTWARE: PlanningSettings = { profile: "software_development", kinds: KINDS, methodology: "story_points", max_block_hours: 100 };
const TITLES: Record<PlanningDocumentKind, string> = {
  lean_canvas: "Lean canvas",
  brd: "Business requirements document (BRD)",
  frd: "Functional requirements document (FRD)",
  nfr: "Nonfunctional requirements document (NFR)",
  ux: "User experience (UX) document",
  backend: "Backend specification",
  openapi: "OpenAPI specification",
  database: "Database specification with ERD",
  jira_plan: "Jira plan",
  jira_register: "Jira register",
};
const EXTRA_FORMATS: Partial<Record<PlanningDocumentKind, Array<"yaml" | "svg" | "csv">>> = {
  openapi: ["yaml"], database: ["svg"], jira_plan: ["csv"], jira_register: ["csv"],
};
const CATALOG = (settings: PlanningSettings): PlanningCatalog => ({
  settings,
  items: KINDS.map((kind, index) => ({
    kind,
    title: TITLES[kind],
    order: (index + 1) * 10,
    formats: ["markdown", "json", ...(EXTRA_FORMATS[kind] ?? [])],
    dependencies: [],
  })),
});

function document(kind: PlanningDocumentKind, status = "draft", selected = true): PlanningDocument {
  return {
    id: `doc-${kind}`,
    proposal_id: "p",
    kind,
    title: TITLES[kind],
    selected,
    current_version: 1,
    created_at: "2026-11-09T00:00:00Z",
    updated_at: "2026-11-09T00:00:00Z",
    formats: ["markdown", "json", ...(EXTRA_FORMATS[kind] ?? [])],
    content: { title: TITLES[kind] },
    source_id: status === "reviewed" ? `source-${kind}` : null,
    versions: [{
      id: `version-${kind}-1`, version: 1, status, content_sha256: "a".repeat(64),
      definition_snapshot_id: "snap-1", agent_run_id: "run-1", channel: "agent",
      created_at: "2026-11-09T00:00:00Z", reviewed_at: status === "reviewed" ? "2026-11-09T00:01:00Z" : null,
    }],
  };
}

const JIRA_PLAN: JiraPlan = {
  functional_requirements: [{ id: "R-001", title: "Reviewed requirement" }],
  epics: [{ id: "EPIC-A", title: "Coherent outcome A", outcome: "Outcome A is accepted end to end.", requirement_ids: ["R-001"] }],
  tasks: [{
    id: "JIRA-1", epic_id: "EPIC-A", requirement_ids: ["R-001"], title: "Reviewed task 1",
    prd_description: "Deliver the reviewed outcome for task 1.",
    acceptance_criteria: [{ id: "AC-101", statement: "Task 1 satisfies its reviewed outcome.", verification: "Reviewed acceptance test" }],
    dependencies: [], primary_role: "senior", coverage_key: "functional.build", story_points: "10", hours_per_story_point: "4",
    evidence_basis: {
      status: "judgment", note: "Reviewed task-specific rate evidence for JIRA-1.",
      sources: [{ source_id: "reviewed-jira-plan", title: "Reviewed Jira plan", locator: "tasks/JIRA-1", excerpt: "Task rate and basis reviewed together." }],
    },
  }, {
    id: "JIRA-2", epic_id: "EPIC-A", requirement_ids: ["R-001"], title: "Reviewed task 2",
    prd_description: "Test the reviewed outcome for task 2.",
    acceptance_criteria: [{ id: "AC-102", statement: "Task 2 satisfies its reviewed outcome.", verification: "Reviewed integration test" }],
    dependencies: ["JIRA-1"], primary_role: "engineer_qa", coverage_key: "functional.test", story_points: "5", hours_per_story_point: "12",
    evidence_basis: { status: "judgment", note: "QA rate reviewed with the supporting effort.", sources: [] },
  }],
  delivery_blocks: [{
    id: "BLOCK-A", title: "Coherent outcome A", epic_id: "EPIC-A", primary_role: "senior", task_ids: ["JIRA-1", "JIRA-2"],
    acceptance_criteria: [{ id: "AC-201", statement: "Outcome A is accepted end to end.", verification: "Reviewed outcome demonstration" }],
    dependencies: [], story_points: "15", hours: "100",
  }],
  complexity_drivers: [],
  methodology: { name: "story_points", assumptions: ["Every task uses its own reviewed hours-per-point rate."], calibration_status: "not_calibrated", sources: [] },
  sources: [],
};

function jiraDocument(status = "reviewed", content: JiraPlan = JIRA_PLAN): PlanningDocument {
  return { ...document("jira_plan", status), content: content as unknown as Record<string, unknown> };
}

function engineRun(status: string): EngineRun {
  return {
    id: "engine-run-jira", proposal_id: "p", created_at: "2026-11-09T00:02:00Z", created_by: "ui", status,
    reason: status === "gate_failed" ? "Delivery block cap failed" : null, p70_hours: status === "complete" ? "100" : null,
    adopted: false, scenario_only: false,
    inputs: { bidding_methodology: "story_points", delivery_block_cap_hours: "100" },
    outputs: { client: { hours: status === "complete" ? { P70: "100" } : {}, menu: [], recommended: null, target_date: null, bidding_methodology: "story_points" } },
  };
}

function job(status: string): WriteJob {
  return {
    id: "job-1", proposal_id: "p", kind: "planning_documents", status,
    agent_run_id: status === "queued" ? null : "run-1", error: status === "failed" ? "Generation stopped" : null,
    created_at: "2026-11-09T00:00:00Z", started_at: null, finished_at: null, held: null,
  };
}

function setup(settings = GENERAL, documents: PlanningDocument[] = []) {
  const catalog = vi.spyOn(api, "planningDocumentCatalog").mockResolvedValue(CATALOG(settings));
  const list = vi.spyOn(api, "planningDocuments").mockResolvedValue(documents);
  vi.spyOn(api, "planningDocumentDownload").mockImplementation(async (_proposal, id) => `# Preview for ${id}\n\nDraft synthesis`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const changed = vi.fn();
  render(
    <ChakraProvider>
      <QueryClientProvider client={client}>
        <PlanningDocuments proposalId="p" onChanged={changed} />
      </QueryClientProvider>
    </ChakraProvider>,
  );
  return { catalog, list, client, changed };
}

async function openJiraWorkspace() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /^Jira plan/ }));
  await user.click(screen.getByRole("tab", { name: "Jira workspace" }));
  expect(await screen.findByTestId("jira-workspace")).toBeTruthy();
  return user;
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("keeps a feature-off proposal collapsed until the user opts in", async () => {
  const { list } = setup();
  const open = await screen.findByRole("button", { name: "Open planning documents" });
  expect(screen.getByText(/existing proposal workflow is unchanged/)).toBeTruthy();
  expect(screen.queryByRole("checkbox", { name: "Lean canvas" })).toBeNull();
  expect(list).not.toHaveBeenCalled();
  await userEvent.click(open);
  expect(await screen.findByRole("checkbox", { name: "Lean canvas" })).toBeTruthy();
  expect(screen.getAllByRole("checkbox", { name: /Lean canvas|Business requirements|Functional requirements|Nonfunctional requirements|User experience|Backend specification|OpenAPI specification|Database specification|Jira/ })).toHaveLength(10);
});

it("does not change settings on profile selection; Apply loads all software defaults", async () => {
  const update = vi.spyOn(api, "updatePlanningDocumentSettings").mockResolvedValue(SOFTWARE);
  setup();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Open planning documents" }));
  await user.selectOptions(await screen.findByLabelText("Document profile"), "software_development");
  expect(update).not.toHaveBeenCalled();
  expect((screen.getByRole("checkbox", { name: "Lean canvas" }) as HTMLInputElement).checked).toBe(false);
  await user.click(screen.getByRole("button", { name: "Apply profile defaults" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("p", { profile: "software_development", apply_profile: true }));
  await waitFor(() => expect((screen.getByRole("checkbox", { name: "Lean canvas" }) as HTMLInputElement).checked).toBe(true));
  expect(((await screen.findByLabelText("Bidding methodology")) as HTMLSelectElement).value).toBe("story_points");
  expect((screen.getByRole("checkbox", { name: /Cap each coherent delivery block/ }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getAllByRole("checkbox", { name: /Lean canvas|Business requirements|Functional requirements|Nonfunctional requirements|User experience|Backend specification|OpenAPI specification|Database specification|Jira/ }).filter((box) => (box as HTMLInputElement).checked)).toHaveLength(10);
});

it("saves checkbox, methodology and cap overrides only explicitly", async () => {
  const update = vi.spyOn(api, "updatePlanningDocumentSettings").mockResolvedValue({ ...GENERAL, kinds: ["brd"], methodology: "mixed" });
  setup();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Open planning documents" }));
  await user.click(await screen.findByRole("checkbox", { name: TITLES.brd }));
  await user.selectOptions(screen.getByLabelText("Bidding methodology"), "mixed");
  expect(update).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Save planning settings" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("p", {
    profile: "general", kinds: ["brd"], methodology: "mixed", max_block_hours: null, apply_profile: false,
  }));
});

it("freezes the current definition and queues generation with the saved kinds", async () => {
  const preview = vi.spyOn(api, "previewDefinition").mockResolvedValue({ text: "source", manifest: [], definition_hash: "hash-1", chars: 6 });
  const snapshot = vi.spyOn(api, "createDefinitionSnapshot").mockResolvedValue({ id: "snap-new", definition_hash: "hash-1", chars: 6 });
  const generate = vi.spyOn(api, "generatePlanningDocuments").mockResolvedValue(job("queued"));
  vi.spyOn(api, "writeJob").mockResolvedValue(job("queued"));
  setup(SOFTWARE);
  const button = await screen.findByRole("button", { name: "Generate selected documents" });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  await userEvent.click(button);
  await waitFor(() => expect(generate).toHaveBeenCalledWith("p", { definition_snapshot_id: "snap-new", kinds: KINDS }));
  expect(preview).toHaveBeenCalledWith("p");
  expect(snapshot).toHaveBeenCalledWith("p", "hash-1");
  expect(await screen.findByText("Generation job queued")).toBeTruthy();
});

it("polls a failed job and shows its general and per-kind errors", async () => {
  const preview = vi.spyOn(api, "previewDefinition");
  vi.spyOn(api, "generatePlanningDocuments").mockResolvedValue(job("failed"));
  vi.spyOn(api, "writeJob").mockResolvedValue(job("failed"));
  vi.spyOn(api, "proposalRuns").mockResolvedValue([{
    id: "run-1", output_json: JSON.stringify({ versions: {}, failures: { frd: "ValueError: invalid requirement" } }),
  } as AgentRun]);
  setup(SOFTWARE);
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/Definition snapshot ID/), "snap-existing");
  await user.click(screen.getByRole("button", { name: "Generate selected documents" }));
  expect(await screen.findByText("Generation stopped")).toBeTruthy();
  expect(await screen.findByText(/invalid requirement/)).toBeTruthy();
  expect(screen.getByTestId("planning-error-frd")).toBeTruthy();
  expect(preview).not.toHaveBeenCalled();
});

it("shows Markdown and every applicable download link", async () => {
  setup(SOFTWARE, [document("openapi", "reviewed"), document("database", "reviewed"), document("jira_plan", "reviewed")]);
  expect(await screen.findByText(/# Preview for doc-openapi/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "Markdown" }).getAttribute("href")).toBe("/api/v1/proposals/p/planning-documents/doc-openapi/download?format=markdown");
  expect(screen.getByRole("link", { name: "JSON" }).getAttribute("href")).toContain("format=json");
  expect(screen.getByRole("link", { name: "YAML" }).getAttribute("href")).toContain("format=yaml");
  await userEvent.click(screen.getByRole("button", { name: /Database specification with ERD/ }));
  expect((await screen.findByRole("link", { name: "ERD SVG" })).getAttribute("href")).toContain("format=svg");
  await userEvent.click(screen.getByRole("button", { name: /^Jira plan/ }));
  expect((await screen.findByRole("link", { name: "CSV" })).getAttribute("href")).toContain("format=csv");
});

it("validates JSON locally and saves a structured edit as a new draft", async () => {
  const edit = vi.spyOn(api, "editPlanningDocument").mockResolvedValue(document("brd"));
  setup(SOFTWARE, [document("brd")]);
  const user = userEvent.setup();
  const editor = await screen.findByRole("textbox", { name: "Structured JSON" });
  await user.clear(editor);
  await user.paste("{");
  await user.click(screen.getByRole("button", { name: "Save JSON as new draft" }));
  expect(await screen.findByText(/Expected property name/)).toBeTruthy();
  expect(edit).not.toHaveBeenCalled();
  await user.clear(editor);
  await user.paste('{"business_problem":"Updated"}');
  await user.click(screen.getByRole("button", { name: "Save JSON as new draft" }));
  await waitFor(() => expect(edit).toHaveBeenCalledWith("p", "doc-brd", { business_problem: "Updated" }, 1));
});

it("keeps the derived Jira register read-only and directs edits to the plan", async () => {
  setup(SOFTWARE, [document("jira_register")]);
  expect(await screen.findByText(/derived from the current Jira plan/)).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Structured JSON" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Save JSON as new draft" })).toBeNull();
});

it("reviews the exact draft before allowing source selection", async () => {
  const draft = document("brd", "draft", true);
  const reviewed = document("brd", "reviewed", true);
  const review = vi.spyOn(api, "reviewPlanningDocument").mockResolvedValue(reviewed);
  const selection = vi.spyOn(api, "setPlanningDocumentSelection").mockResolvedValue(document("brd", "reviewed", false));
  const { list, changed } = setup(SOFTWARE, [draft]);
  const user = userEvent.setup();
  const include = await screen.findByRole("checkbox", { name: "Include reviewed version in proposal" });
  expect((include as HTMLInputElement).disabled).toBe(true);
  list.mockResolvedValue([reviewed]);
  await user.click(screen.getByRole("button", { name: "Review current version" }));
  await waitFor(() => expect(review).toHaveBeenCalledWith("p", "doc-brd"));
  await waitFor(() => expect((screen.getByRole("checkbox", { name: "Include reviewed version in proposal" }) as HTMLInputElement).disabled).toBe(false));
  expect(changed).toHaveBeenCalled();
  await user.click(screen.getByRole("checkbox", { name: "Include reviewed version in proposal" }));
  await waitFor(() => expect(selection).toHaveBeenCalledWith("p", "doc-brd", false));
});

it("round-trips planning document selections through proposal create, update and read contracts", async () => {
  const selections: PlanningDocumentKind[] = ["brd", "frd", "openapi"];
  const fetchMock = vi.fn().mockImplementation(async () => ({
    ok: true,
    json: async () => ({ planning_document_kinds: selections }),
    text: async () => JSON.stringify({ planning_document_kinds: selections }),
  }));
  vi.stubGlobal("fetch", fetchMock);

  const created = await api.createProposal({ client_id: "c1", title: "Planned", planning_document_kinds: selections });
  const updated = await api.updateProposal("p1", { planning_document_kinds: selections });
  const read = await api.proposal("p1");

  expect(created.planning_document_kinds).toEqual(selections);
  expect(updated.planning_document_kinds).toEqual(selections);
  expect(read.planning_document_kinds).toEqual(selections);
  for (const index of [0, 1]) {
    const body = JSON.parse(String(fetchMock.mock.calls[index][1]?.body)) as Record<string, unknown>;
    expect(body.planning_document_kinds).toEqual(selections);
    expect("planning_document_kinds_json" in body).toBe(false);
  }
  expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/proposals");
  expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/proposals/p1");
  expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/proposals/p1");
});

it("shows deterministic complexity missing states, Jira detail, rate evidence and exact block totals", async () => {
  setup(SOFTWARE, [jiraDocument()]);
  await openJiraWorkspace();

  const frd = screen.getByTestId("complexity-frd");
  expect(within(frd).getByText("not_provided")).toBeTruthy();
  expect(within(frd).getByText("—")).toBeTruthy();
  expect(within(frd).getByText(/no complexity score was inferred/)).toBeTruthy();
  const jira = screen.getByTestId("complexity-jira_plan");
  expect(within(jira).getByText("3")).toBeTruthy();
  expect(within(jira).getByText(/2 Jira tasks \+ 1 task dependencies = 3/)).toBeTruthy();
  expect(screen.getAllByText("not_calibrated").length).toBeGreaterThan(0);

  expect(screen.getByText("EPIC-A — Coherent outcome A")).toBeTruthy();
  expect(screen.getByText("10 story points × 4 hours/point = 40 hours")).toBeTruthy();
  expect(screen.getByText("5 story points × 12 hours/point = 60 hours")).toBeTruthy();
  expect(screen.getByText(/Reviewed task-specific rate evidence for JIRA-1/)).toBeTruthy();
  expect(screen.getByText(/AC-101: Task 1 satisfies its reviewed outcome/)).toBeTruthy();
  expect(screen.getByText("15 story points · 100 hours")).toBeTruthy();
  expect(screen.getByText("Within 100-hour cap")).toBeTruthy();
});

it("requires the exact Jira version to be reviewed before creating an engine run", async () => {
  const create = vi.spyOn(api, "createJiraEngineRun");
  setup(SOFTWARE, [jiraDocument("draft")]);
  await openJiraWorkspace();

  const button = screen.getByRole("button", { name: "Generate Engine Run" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(screen.getByText(/Review this exact Jira version before generating/)).toBeTruthy();
  expect(create).not.toHaveBeenCalled();
});

it("creates a run from the reviewed Jira version, polls it and shows engine results", async () => {
  const create = vi.spyOn(api, "createJiraEngineRun").mockResolvedValue(engineRun("running"));
  const poll = vi.spyOn(api, "engineRun")
    .mockResolvedValueOnce(engineRun("running"))
    .mockResolvedValueOnce(engineRun("complete"));
  const { client } = setup(SOFTWARE, [jiraDocument()]);
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const listInvalidations = () => invalidate.mock.calls.filter(([options]) => (
    JSON.stringify(options) === JSON.stringify({ queryKey: ["engine-runs", "p"] })
  )).length;
  const user = await openJiraWorkspace();

  await user.click(screen.getByRole("button", { name: "Generate Engine Run" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith("p", "doc-jira_plan", "version-jira_plan-1"));
  await waitFor(() => expect(listInvalidations()).toBe(1));
  await waitFor(() => expect(poll).toHaveBeenCalledTimes(2), { timeout: 4000 });
  expect(await screen.findByText("Engine run complete", {}, { timeout: 4000 })).toBeTruthy();
  await waitFor(() => expect(listInvalidations()).toBe(2));
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["engine-run", "p", "engine-run-jira"] });
  expect(screen.getByText("P70: 100 hours")).toBeTruthy();
  expect(screen.getByText(/Results are available in Engine Runs below/)).toBeTruthy();
});

it("shows oversized block errors and keeps the run uncreated", async () => {
  const oversized = JSON.parse(JSON.stringify(JIRA_PLAN)) as JiraPlan;
  oversized.delivery_blocks[0].hours = "101";
  const message = "BLOCK-A has 101 hours, exceeding the 100-hour cap; provide an explicit coherent decomposition instead of splitting the block arbitrarily";
  const create = vi.spyOn(api, "createJiraEngineRun").mockRejectedValue(new Error(JSON.stringify({ detail: message })));
  setup(SOFTWARE, [jiraDocument("reviewed", oversized)]);
  const user = await openJiraWorkspace();

  expect(screen.getByText("Over 100-hour cap")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Generate Engine Run" }));
  expect(await screen.findByText(message)).toBeTruthy();
  expect(create).toHaveBeenCalledTimes(1);
  expect(screen.queryByTestId("jira-engine-run-result")).toBeNull();
});

it("derives unauthored epic blocks and distinguishes a provided zero from a missing document", async () => {
  const unblocked = { ...JIRA_PLAN, delivery_blocks: [] };
  const frd = { ...document("frd", "reviewed"), content: { requirements: [], sources: [] } };
  setup(SOFTWARE, [jiraDocument("reviewed", unblocked), frd]);
  await openJiraWorkspace();

  const block = screen.getByTestId("jira-block-BLOCK-001");
  expect(within(block).getByText("15 story points · 100 hours")).toBeTruthy();
  expect(within(block).getByText(/AC-103: Outcome A is accepted end to end/)).toBeTruthy();
  const factor = screen.getByTestId("complexity-frd");
  expect(within(factor).getByText("provided")).toBeTruthy();
  expect(within(factor).getByText("0")).toBeTruthy();
  expect(within(factor).queryByText("not_provided")).toBeNull();
});
