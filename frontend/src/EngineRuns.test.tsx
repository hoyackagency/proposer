// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EngineRuns } from "./EngineRuns";
import { api, type EngineRun } from "./api/client";

const row = (id: string, over = {}) => ({ row_id: id, resources: 1, pace: "std", priced: true, selectable: true, advice: null, recommended: false, ...over });

function setup(over: { offer?: unknown; exception?: unknown; reject?: boolean; run?: EngineRun } = {}) {
  const adopted = { id: "r", created_at: "2026-01-01T00:00:00Z", created_by: "u", status: "complete", reason: null, p70_hours: "100", adopted: true, scenario_only: false };
  vi.spyOn(api, "engineRuns").mockResolvedValue([adopted]);
  vi.spyOn(api, "engineRun").mockResolvedValue(over.run ?? {
    ...adopted, proposal_id: "p",
    outputs: { client: { hours: { P70: "100" }, menu: [row("ok"), row("risky", { selectable: false })], recommended: null, target_date: null } },
  } as EngineRun);
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({ offer: (over.offer ?? null) as never, exception: over.exception as never, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [] });
  vi.spyOn(api, "getEngineRunFindings").mockResolvedValue({ run_id: "r", offered: false, findings: [] });
  vi.spyOn(api, "listEngineChecks").mockResolvedValue([]);
  vi.spyOn(api, "automaticReview").mockResolvedValue(null as never);
  const set = vi.spyOn(api, "setEngineOffer");
  if (over.reject) set.mockRejectedValue(new Error("row risky needs owner review")); else set.mockResolvedValue({ run_id: "r", row_id: "x" });
  render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <EngineRuns proposalId="p" />
      </QueryClientProvider>
    </ChakraProvider>,
  );
  return set;
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("offers a selectable row immediately, without a reason", async () => {
  const set = setup();
  const radios = await screen.findAllByRole("radio");
  await userEvent.click(radios[0]);
  await waitFor(() => expect(set).toHaveBeenCalledWith("p", "r", "ok"));
});

it("asks for a reason before offering an unselectable row", async () => {
  const set = setup();
  const radios = await screen.findAllByRole("radio");
  await userEvent.click(radios[1]);
  expect(set).not.toHaveBeenCalled();
  const submit = await screen.findByRole("button", { name: "Offer with exception" });
  await userEvent.click(submit);
  expect(set).not.toHaveBeenCalled();
  await userEvent.type(screen.getByRole("textbox", { name: "Exception reason" }), "  Owner approved  ");
  await userEvent.click(screen.getByRole("button", { name: "Offer with exception" }));
  await waitFor(() => expect(set).toHaveBeenCalledWith("p", "r", "risky", "Owner approved"));
});

it("cancel closes the reason input without offering", async () => {
  const set = setup();
  await userEvent.click((await screen.findAllByRole("radio"))[1]);
  await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("button", { name: "Offer with exception" })).toBeNull();
  expect(set).not.toHaveBeenCalled();
});

it("keeps the reason box open when the server rejects the exception", async () => {
  const set = setup({ reject: true });
  await userEvent.click((await screen.findAllByRole("radio"))[1]);
  await userEvent.type(await screen.findByRole("textbox", { name: "Exception reason" }), "because");
  await userEvent.click(screen.getByRole("button", { name: "Offer with exception" }));
  await waitFor(() => expect(set).toHaveBeenCalledWith("p", "r", "risky", "because"));
  expect(screen.getByRole("textbox", { name: "Exception reason" })).toBeTruthy();
});

it("shows the stored offer exception", async () => {
  setup({ offer: { run_id: "r", row_id: "risky" }, exception: { reason: "Owner signed off", channel: "ui" } });
  expect(await screen.findByText("Offered with exception: Owner signed off")).toBeTruthy();
});

function twoRuns() {
  const mk = (id: string, adopted: boolean, created: string) => ({ id, created_at: created, created_by: "u", status: "complete", reason: null, p70_hours: "100", adopted, scenario_only: false });
  const check = { id: "c1", run_id: "r", method: "analogy", author: "a", independence: "independent", shared_inputs: [], total_hours: "90",
    primary_p50_hours: "100", divergence: "0.3", threshold: "0.2", status: "divergent", state: "divergent_unreconciled", channel: "ui",
    created_at: "2026-01-01T00:00:00Z", latest_reconciliation: null };
  vi.spyOn(api, "engineRuns").mockResolvedValue([mk("r2", false, "2026-01-02T00:00:00Z"), mk("r", true, "2026-01-01T00:00:00Z")]);
  vi.spyOn(api, "engineRun").mockImplementation(async (_p, id) => ({ ...mk(id, id === "r", "2026-01-01T00:00:00Z"), proposal_id: "p", outputs: { packages: [] } }) as unknown as EngineRun);
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({ offer: null, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [] });
  vi.spyOn(api, "automaticReview").mockResolvedValue(null as never);
  const findings = vi.spyOn(api, "getEngineRunFindings").mockImplementation(async (_p, id) => ({
    run_id: id, offered: false, findings: id === "r2" ? [{ code: "X", severity: "warn", message: "Only on r2", ids: [] }] : [] }));
  vi.spyOn(api, "listEngineChecks").mockImplementation(async (_p, id) => [{ ...check, run_id: id }] as never);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><EngineRuns proposalId="p" /></QueryClientProvider></ChakraProvider>);
  return findings;
}

it("opens a non-adopted run and shows its findings", async () => {
  const findings = twoRuns();
  await screen.findByRole("textbox", { name: "Reconciliation explanation" });
  expect(screen.queryByText("Only on r2")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "View" }));
  expect(await screen.findByText("Only on r2")).toBeTruthy();
  expect(findings).toHaveBeenCalledWith("p", "r2");
});

it("state resets when run changes", async () => {
  twoRuns();
  const box = await screen.findByRole("textbox", { name: "Reconciliation explanation" });
  await userEvent.type(box, "typed for run r");
  expect((box as HTMLTextAreaElement).value).toBe("typed for run r");
  await userEvent.click(screen.getByRole("button", { name: "View" }));
  await screen.findByText("Only on r2");
  const fresh = await screen.findByRole("textbox", { name: "Reconciliation explanation" });
  expect((fresh as HTMLTextAreaElement).value).toBe("");
});

it("renders nothing and does not throw when there are no engine runs", async () => {
  vi.spyOn(api, "engineRuns").mockResolvedValue([]);
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({ offer: null, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [] });
  vi.spyOn(api, "automaticReview").mockResolvedValue(null as never);
  const { container } = render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><EngineRuns proposalId="p" /></QueryClientProvider></ChakraProvider>);
  await waitFor(() => expect(api.engineRuns).toHaveBeenCalled());
  expect(container.textContent).toBe("");
});


function phase3Integration(scenario = false) {
  const summary = {
    id: scenario ? "scenario" : "r3", created_at: "2026-01-03T00:00:00Z", created_by: "u", status: "complete", reason: null,
    p70_hours: "100", adopted: false, scenario_only: scenario,
  };
  vi.spyOn(api, "engineRuns").mockResolvedValue([summary]);
  vi.spyOn(api, "engineRun").mockResolvedValue({
    ...summary, proposal_id: "p", versions: { methods_engine: "mm-1", scenario_engine: "airisk-1" },
    outputs: {
      packages: [], ai: null, risk: null,
      uncertainty: {
        method: "cone", label: "Hoyack model policy; not calibrated forecast", quote_policy: { version: "quote.v1", percentile: 70 },
        modeled_percentile: 70, scenario_range: { P50: "90", P70: "100", P80: "110" }, measured_coverage: "not_assessed",
        calibration: "not_validated", use_status: scenario ? "scenario_only" : "committed",
      },
      ...(scenario ? { scenario: { base_run_id: "base", comparison_id: "comparison", driver: "no_ai" as const, parameters: {}, use_status: "scenario_only" as const } } : {}),
    },
  } as EngineRun);
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({ offer: null, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [] });
  vi.spyOn(api, "getEngineRunFindings").mockResolvedValue({ run_id: summary.id, offered: false, findings: [] });
  vi.spyOn(api, "listEngineChecks").mockResolvedValue([]);
  vi.spyOn(api, "listEstimateComparisons").mockResolvedValue([]);
  vi.spyOn(api, "automaticReview").mockResolvedValue(null as never);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><EngineRuns proposalId="p" /></QueryClientProvider></ChakraProvider>);
}

it("opens the Risk & Scenarios workspace for a Phase 3 run", async () => {
  phase3Integration();
  expect(await screen.findByTestId("engine-scenarios")).toBeTruthy();
  expect(screen.getByText(/Quote quote.v1, modeled P70/)).toBeTruthy();
  expect(api.listEstimateComparisons).toHaveBeenCalledWith("p");
});

it("shows sensitivity runs as non-offerable instead of presenting Adopt", async () => {
  phase3Integration(true);
  expect(await screen.findByText(/this run cannot be adopted or offered/)).toBeTruthy();
  expect(screen.getAllByText("Scenario only").length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "Adopt" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Run comparison" })).toBeNull();
});


it("uses summary lineage to hide Adopt for an unopened scenario while viewing the base", async () => {
  const base = {
    id: "base", created_at: "2026-01-01T00:00:00Z", created_by: "u", status: "complete", reason: null,
    p70_hours: "100", adopted: true, scenario_only: false,
  };
  const scenario = {
    id: "scenario", created_at: "2026-01-02T00:00:00Z", created_by: "u", status: "complete", reason: null,
    p70_hours: "110", adopted: false, scenario_only: true,
  };
  vi.spyOn(api, "engineRuns").mockResolvedValue([base, scenario]);
  const detail = vi.spyOn(api, "engineRun").mockImplementation(async (_p, id) => {
    if (id !== "base") throw new Error("scenario detail must not be opened");
    return { ...base, proposal_id: "p", outputs: { packages: [] } } as EngineRun;
  });
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({ offer: null, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [] });
  vi.spyOn(api, "getEngineRunFindings").mockResolvedValue({ run_id: "base", offered: false, findings: [] });
  vi.spyOn(api, "listEngineChecks").mockResolvedValue([]);
  vi.spyOn(api, "automaticReview").mockResolvedValue(null as never);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><EngineRuns proposalId="p" /></QueryClientProvider></ChakraProvider>);

  const badge = await screen.findByText("Scenario only");
  const scenarioRow = badge.parentElement!;
  expect(within(scenarioRow).getByRole("button", { name: "View" })).toBeTruthy();
  expect(within(scenarioRow).queryByRole("button", { name: "Adopt" })).toBeNull();
  expect(detail).toHaveBeenCalledWith("p", "base");
  expect(detail).not.toHaveBeenCalledWith("p", "scenario");
});

it("shows story-point methodology and task-level delivery-block pricing detail", async () => {
  const run = {
    id: "r", proposal_id: "p", created_at: "2026-01-01T00:00:00Z", created_by: "u", status: "complete", reason: null,
    p70_hours: "60", adopted: true, scenario_only: false,
    inputs: { bidding_methodology: "story_points", delivery_block_cap_hours: "100" },
    outputs: {
      client: {
        hours: { P70: "60" }, menu: [row("story")], recommended: "story", target_date: null, bidding_methodology: "story_points",
        delivery_blocks: [{
          id: "BLOCK-A", package_id: "WP-001", title: "Coherent outcome A", epic_id: "EPIC-A", primary_role: "senior",
          acceptance_criteria: [{ id: "AC-201", statement: "Outcome A is accepted end to end.", verification: "Outcome demonstration" }],
          dependencies: [], story_points: "10", hours: "60",
          tasks: [{
            id: "JIRA-1", requirement_ids: ["R-001"], title: "Reviewed task 1", primary_role: "senior", coverage_key: "functional.build",
            story_points: "10", hours_per_story_point: "6", hours: "60", dependencies: [],
            acceptance_criteria: [{ id: "AC-101", statement: "Task 1 satisfies its reviewed outcome.", verification: "Reviewed acceptance test" }],
            evidence_basis: { status: "judgment", note: "Task-specific rate reviewed with actual delivery evidence.", sources: [] },
          }],
        }],
      },
    },
  } as EngineRun;
  setup({ run });

  expect(await screen.findByText("Methodology")).toBeTruthy();
  expect(screen.getByText("Story points", { selector: "span" })).toBeTruthy();
  const pricing = await screen.findByTestId("story-point-pricing");
  expect(within(pricing).getByText("BLOCK-A — Coherent outcome A")).toBeTruthy();
  expect(within(pricing).getByText("JIRA-1 — Reviewed task 1")).toBeTruthy();
  expect(within(pricing).getByText("Within 100-hour cap")).toBeTruthy();
  expect(within(pricing).getByText(/AC-101: Task 1 satisfies its reviewed outcome/)).toBeTruthy();
  expect(within(pricing).getByText(/Task-specific rate reviewed with actual delivery evidence/)).toBeTruthy();
});

it("names a methodology other than story points in words, not its stored value", async () => {
  const run = {
    id: "r", proposal_id: "p", created_at: "2026-01-01T00:00:00Z", created_by: "u", status: "complete", reason: null,
    p70_hours: "100", adopted: true, scenario_only: false,
    outputs: { client: { hours: { P70: "100" }, menu: [row("ok")], recommended: null, target_date: null, bidding_methodology: "bottom_up" } },
  } as EngineRun;
  setup({ run });

  expect(await screen.findByText("Methodology")).toBeTruthy();
  expect(screen.getByText("Bottom-up", { selector: "span" })).toBeTruthy();
  expect(screen.queryByText("bottom_up")).toBeNull();
});
