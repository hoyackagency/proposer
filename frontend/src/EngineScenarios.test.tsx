// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EngineScenarios } from "./EngineScenarios";
import {
  api, type ComparisonDriverKind, type ComputePriceCatalog, type EngineComputeBudget, type EngineRun, type EstimateComparison,
} from "./api/client";

const metric = (unit: string, before: string | null, after: string | null, delta: string | null, reason: string | null = null) => ({
  status: before === null || after === null ? "not_calculated" as const : "calculated" as const,
  unit, before, after, delta, reason,
});

const comparison = (over: Partial<EstimateComparison> = {}): EstimateComparison => ({
  id: "comparison-1", proposal_id: "p", base_run_id: "r", scenario_run_id: "scenario-1", row_id: "row-1",
  driver: { kind: "sfp_size_multiplier", multiplier: "1.1" },
  delta: {
    row_id: "row-1", quote_percentile: 80, use_status: "scenario_only",
    effort: metric("person_hours", "100", "80", "-20"),
    schedule: {
      elapsed_weeks: metric("weeks", "10", "12", "2"),
      end_date: metric("calendar_days", "2026-01-10", "2026-01-12", "2"),
    },
    internal_delivery_cost: metric("USD", "9000.01", "10000.01", "1000"),
    selling_price: metric("USD", "15000", "14000", "-1000"),
  },
  driver_sha256: "driver", delta_sha256: "delta", base_run_sha256: "base", scenario_run_sha256: "scenario",
  channel: "ui", created_at: "2026-01-01T00:00:00Z", ...over,
});

const budget = (purpose: EngineComputeBudget["purpose"], amount: string): EngineComputeBudget => ({
  purpose, catalog_version: "compute-test.v1", status: "calculated", currency: "USD",
  known_subtotal: amount, display_known_subtotal: amount, allowance: "1", display_allowance: "1",
  total: String(Number(amount) + 1), display_total: String(Number(amount) + 1), reasons: [],
  lines: [{
    usage_id: `${purpose}-tokens`, kind: "input_tokens", status: "calculated", reason: null, quantity: "1000", unit: "tokens",
    price_id: `${purpose}.input`, price_version: `${purpose}.v1`, provider: "synthetic", model: "test", price_per_unit: "0.001",
    currency: "USD", effective_from: "2026-01-01", effective_to: null, price_basis: "Synthetic test price", billing_role: "bundle",
    bundle_id: null, basis: "test usage", amount, display_amount: amount,
  }],
});

const makeRun = (id = "r"): EngineRun => ({
  id, created_at: "2026-01-01T00:00:00Z", created_by: "owner", status: "complete", reason: null, p70_hours: "100", adopted: false,
  scenario_only: false,
  proposal_id: "p", versions: { methods_engine: "mm-1", scenario_engine: "airisk-1" },
  inputs: {
    ai: { applications: [{
      assumption_id: "hypothesis.3x", parameter_type: null, effect: null,
      targets: [{ package_id: "WP-001", coverage_key: "functional.build", r_id: "R-001" }],
      transfer_rationale: "Explicit synthetic hypothesis",
      applicability: { status: "reviewed_scenario", rationale: "Suitable only as a scenario", reviewer: "owner" },
      incremental_evidence: null,
      oversight: [
        { key: "ai_oversight.orchestration", disposition: "not_applicable", package_id: null, reason: "No orchestration" },
        { key: "ai_oversight.review", disposition: "package", package_id: "WP-002", reason: "Review package" },
        { key: "ai_oversight.rework", disposition: "source_included", package_id: null, reason: "Included in source" },
      ],
    }] },
    capacity: { role_availability: { senior: "20" } },
    packages: [{ package_id: "WP-001", method: "sfp_parametric" }, { package_id: "WP-002", method: "bottom_up" }],
  },
  outputs: {
    client: {
      hours: { P80: "100" }, recommended: "row-1", target_date: null,
      menu: [
        { row_id: "row-1", resources: 1, pace: "std", priced: true, selectable: false, advice: "scenario", recommended: true },
        { row_id: "row-2", resources: 2, pace: "fast", priced: true, selectable: false, advice: "scenario", recommended: false },
      ],
    },
    packages: [
      { package_id: "WP-001", title: "Core", package_class: "functional", method: "sfp_parametric", rationale: "test", r_ids: ["R-001"], coverage: ["build"], base_hours: "100", evidence_status: "inferred" },
      { package_id: "WP-002", title: "Review", package_class: "ai_oversight", method: "bottom_up", rationale: "test", r_ids: [], coverage: ["review"], base_hours: "10", evidence_status: "judgment" },
    ],
    ai: {
      use_status: "scenario_only", warnings: ["Benchmark AI inclusion is unknown"],
      adjustments: [{
        target: { package_id: "WP-001", coverage_key: "functional.build", r_id: "R-001" }, application_index: 0, item_id: "I-1",
        assumption_id: "hypothesis.3x", assumption_version: "hypothesis.v1", parameter_type: "throughput_multiplier", effect: "3",
        original_metric: "explicit throughput hypothesis", baseline_eligible: "60", adjusted_eligible: "20", unaffected: "40",
        baseline: "100", resultant: "60", savings: "40", added: "0", adjustment: "-40", evidence_status: "judgment",
        use_status: "scenario_only", warnings: ["Not a measured Hoyack saving"], formula: "eligible_hours.divide_throughput_multiplier.v1",
        assertion: "ai.application.0.assumption",
      }],
    },
    uncertainty: {
      method: "monte_carlo", label: "Modeled scenario range; not calibrated accuracy", quote_policy: { version: "quote.v1", percentile: 80 },
      modeled_percentile: 80, scenario_range: { P50: "90", P70: "100", P80: "110" }, measured_coverage: "not_assessed",
      calibration: "not_validated", use_status: "scenario_only",
    },
    risk: {
      method: "monte_carlo", algorithm: "splitmix64-acklam-v1", quantile_rule: "sorted_linear.v1", allocation_rule: "variance_contribution.v1",
      trials: 10000, seed: 42, totals: { P50: "90", P70: "100", P80: "110" }, allocation_weights: { "WP-001": "1" },
      converged: true, use_status: "committed", warnings: [],
      convergence: {
        converged: true, rule: "ten_batch_relative_spread.v1", threshold: "0.05",
        batches: { P80: { batch_quantiles: ["109", "110", "111"], relative_spread: "0.018" } },
      },
      model: {
        trials: 10000, seed: 42,
        packages: [{
          package_id: "WP-001", distribution: "split_lognormal", p50: "1", p10: "0.8", p90: "1.3", rationale: "measured spread",
          basis: { status: "inferred", note: "Synthetic distribution", source_id: null, locator: null }, driver_id: "D-1", loading: "0.5",
        }],
        drivers: [{ driver_id: "D-1", title: "Shared delivery conditions" }],
        events: [{
          risk_id: "RISK-1", title: "Integration delay", driver: "External API", owner: "delivery", probability: "0.25",
          low_hours: "4", mode_hours: "8", high_hours: "16", treatment: "Track and mitigate",
          allocations: [{ package_id: "WP-001", share: "1" }],
          impact_basis: { status: "judgment", note: "Synthetic impact", source_id: null, locator: null }, overlap: "separate",
        }],
        allowances: [{
          hours: "8", allocations: [{ package_id: "WP-001", share: "1" }], risk_ids: [],
          basis: { status: "judgment", note: "Explicit allowance", source_id: null, locator: null },
        }],
      },
    },
    internal: {
      rows: [], economics: [{ row_id: "row-1", status: "calculated", reason: null, sell_unit: "100", delivery_cost: "9000.01", price: "15000", margin: "0.4", markup: "0.67" }],
      compute: [budget("proposal", "10.01"), budget("implementation", "20.01"), budget("operation", "30.01")],
    },
  },
});

const priceCatalog: ComputePriceCatalog = {
  version: "compute-test.v1",
  prices: [{
    price_id: "implementation.input", version: "implementation.v1", provider: "synthetic", model: "test", unit: "tokens",
    price_per_unit: "0.001", currency: "USD", effective_from: "2026-01-01", effective_to: null, basis: "Synthetic test price",
    billing_role: "bundle", bundle_id: null, note: "Internal only",
  }],
};

function panel(client: QueryClient, run: EngineRun, onViewRun?: (id: string) => void) {
  return <ChakraProvider><QueryClientProvider client={client}><EngineScenarios proposalId="p" run={run} onViewRun={onViewRun} /></QueryClientProvider></ChakraProvider>;
}

function setup(opts: { run?: EngineRun; comparisons?: EstimateComparison[]; onViewRun?: (id: string) => void; assumptionVersion?: string } = {}) {
  vi.spyOn(api, "listEstimateComparisons").mockResolvedValue(opts.comparisons ?? []);
  vi.spyOn(api, "listAiAssumptions").mockResolvedValue({
    version: "ai-test.v1",
    assumptions: [{
      assumption_id: "hypothesis.3x", version: opts.assumptionVersion ?? "hypothesis.v1", parameter_type: "throughput_multiplier",
      original_metric: "explicit throughput hypothesis", effect: "3", uncertainty: "A hypothesis, not a measured saving",
      source: "Synthetic test", study_dates: "2026", population: "none", tool: "none", harness: "none", model: "none",
      task_class: "build", measurement_boundary: ["functional.build"], evidence_status: "judgment", evidence_strength: "hypothesis",
      default_applicability: "unreviewed",
    }],
  });
  vi.spyOn(api, "listComputePrices").mockResolvedValue(priceCatalog);
  const create = vi.spyOn(api, "createEstimateComparison").mockResolvedValue(comparison({ id: "created-1", scenario_run_id: "scenario-new" }));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const rendered = render(panel(queryClient, opts.run ?? makeRun(), opts.onViewRun));
  return { create, queryClient, ...rendered };
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("renders nothing and starts no queries for legacy or Phase 2 runs", () => {
  const legacy = makeRun();
  delete legacy.versions;
  legacy.outputs = { packages: [] };
  const { container } = setup({ run: legacy });
  expect(container.textContent).toBe("");
  expect(api.listEstimateComparisons).not.toHaveBeenCalled();
  expect(api.listAiAssumptions).not.toHaveBeenCalled();
});

it("shows AI baseline, eligible, adjustment and resultant hours with applicability and evidence", async () => {
  setup();
  const target = await screen.findByText("WP-001 / functional.build / R-001");
  const row = target.closest("tr")!;
  expect(within(row).getByText("100")).toBeTruthy();
  expect(within(row).getAllByText("60", { selector: "td" })).toHaveLength(2);
  expect(within(row).getByText("-40")).toBeTruthy();
  expect(within(row).getByText("Reviewed scenario")).toBeTruthy();
  expect(within(row).getAllByText("Scenario only").length).toBeGreaterThan(0);
  expect(within(row).getByText(/Adjusted eligible 20 h; unaffected 40 h/)).toBeTruthy();
  await userEvent.click(screen.getByText("Assumption evidence"));
  expect(screen.getByText(/Synthetic test; 2026; judgment; hypothesis/)).toBeTruthy();
  expect(screen.getByText("A hypothesis, not a measured saving")).toBeTruthy();
});

it("shows quote semantics, simulation controls, distributions, shared risks and allowances", async () => {
  setup();
  expect(await screen.findByText(/Quote quote.v1, modeled P80/)).toBeTruthy();
  expect(screen.getByText(/calibration not validated; measured coverage not assessed/)).toBeTruthy();
  expect(screen.getByText(/Algorithm splitmix64-acklam-v1; seed 42; 10,000 trials/)).toBeTruthy();
  expect(screen.getByText("Converged")).toBeTruthy();
  expect(screen.getByText(/P80 relative spread 0.018/)).toBeTruthy();
  expect(screen.getByText(/split lognormal: measured spread/)).toBeTruthy();
  expect(screen.getByText("D-1; loading 0.5")).toBeTruthy();
  expect(screen.getByText(/Shared delivery conditions/)).toBeTruthy();
  expect(screen.getByText(/Integration delay/)).toBeTruthy();
  expect(screen.getByText(/Allocated once across WP-001 1/)).toBeTruthy();
  expect(screen.getByText(/8 h across WP-001 1/)).toBeTruthy();
  expect(screen.getByText(/Package P80s are not summed/)).toBeTruthy();
});

it("keeps compute and delivery cost out of the document until internal disclosure", async () => {
  setup({ comparisons: [comparison()] });
  expect(await screen.findByText("Delta: -1000 USD")).toBeTruthy();
  expect(screen.queryByText(/9000.01/)).toBeNull();
  expect(screen.queryByText(/10.01/)).toBeNull();
  expect(screen.queryByText(/0.4/)).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Internal compute & cost deltas" }));
  expect(screen.getByTestId("compute-proposal")).toBeTruthy();
  expect(screen.getByTestId("compute-implementation")).toBeTruthy();
  expect(screen.getByTestId("compute-operation")).toBeTruthy();
  expect(screen.getByText(/9000.01 → 10000.01 USD/)).toBeTruthy();
  expect(screen.getByText("Delta: 1000 USD")).toBeTruthy();
  expect(await screen.findByText(/implementation.input \(implementation.v1\): 0.001 USD\/tokens/)).toBeTruthy();
});

it("renders comparison deltas with independent units and not-calculated reasons", async () => {
  const missing = comparison({
    delta: {
      ...comparison().delta,
      internal_delivery_cost: metric("USD", null, null, null, "base: no labor cost rates"),
    },
  });
  setup({ comparisons: [missing] });
  expect(await screen.findByText("Delta: -20 person_hours")).toBeTruthy();
  expect(screen.getByText("Delta: 2 weeks")).toBeTruthy();
  expect(screen.getByText("Delta: 2 calendar_days")).toBeTruthy();
  expect(screen.getByText("Delta: -1000 USD")).toBeTruthy();
  expect(screen.getByText("2026-01-10 → 2026-01-12")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Internal compute & cost deltas" }));
  expect(screen.getByText("base: no labor cost rates")).toBeTruthy();
  expect(screen.getAllByText("Not calculated").length).toBeGreaterThan(0);
});

const driverCases: Array<{
  kind: ComparisonDriverKind; value?: string; target?: string; parameter?: "throughput_multiplier" | "time_ratio"; expected: unknown;
}> = [
  { kind: "no_ai", expected: { kind: "no_ai" } },
  { kind: "ai_effect", value: "1.19", parameter: "time_ratio", expected: { kind: "ai_effect", assumption_id: "hypothesis.3x", parameter_type: "time_ratio", effect: "1.19" } },
  { kind: "sfp_size_multiplier", value: "1.1", expected: { kind: "sfp_size_multiplier", multiplier: "1.1" } },
  { kind: "pdr_multiplier", value: "0.9", expected: { kind: "pdr_multiplier", multiplier: "0.9" } },
  { kind: "package_hours_multiplier", value: "1.2", target: "WP-002", expected: { kind: "package_hours_multiplier", package_id: "WP-002", multiplier: "1.2" } },
  { kind: "risk_probability", value: "0.25", expected: { kind: "risk_probability", risk_id: "RISK-1", probability: "0.25" } },
  { kind: "risk_impact_multiplier", value: "1.5", expected: { kind: "risk_impact_multiplier", risk_id: "RISK-1", multiplier: "1.5" } },
  { kind: "role_availability", value: "20", target: "senior", expected: { kind: "role_availability", role: "senior", hours_per_week: "20" } },
  { kind: "package_wait_weeks", value: "3", target: "WP-002", expected: { kind: "package_wait_weeks", package_id: "WP-002", wait_weeks: "3" } },
];

it.each(driverCases)("submits the $kind driver with its target and typed value", async ({ kind, value, target, parameter, expected }) => {
  const { create } = setup();
  await screen.findByTestId("engine-scenarios");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Comparison driver" }), kind);
  if (target) await userEvent.selectOptions(screen.getByRole("combobox", { name: "Comparison target" }), target);
  if (parameter) await userEvent.selectOptions(screen.getByRole("combobox", { name: "AI parameter type" }), parameter);
  if (value !== undefined) {
    const input = screen.getByRole("textbox", { name: "Comparison value" });
    await userEvent.clear(input);
    await userEvent.type(input, value);
  }
  await userEvent.click(screen.getByRole("button", { name: "Run comparison" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith("p", { base_run_id: "r", row_id: "row-1", driver: expected }));
});

it("creates no-uplift directly, invalidates run queries and links the returned scenario", async () => {
  const view = vi.fn();
  const { create, queryClient } = setup({ onViewRun: view });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  await userEvent.click(await screen.findByRole("button", { name: "Compare without AI uplift" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith("p", { base_run_id: "r", row_id: "row-1", driver: { kind: "no_ai" } }));
  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["estimate-comparisons", "p"] }));
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["engine-runs", "p"] });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["engine-run", "p"] });
  await userEvent.click(within(await screen.findByTestId("comparison-created")).getByRole("button", { name: "View scenario run" }));
  expect(view).toHaveBeenCalledWith("scenario-new");
});

it("validates values locally without posting", async () => {
  const { create } = setup();
  const input = await screen.findByRole("textbox", { name: "Comparison value" });
  await userEvent.clear(input);
  await userEvent.type(input, "0");
  await userEvent.click(screen.getByRole("button", { name: "Run comparison" }));
  expect(await screen.findByText("SFP scope multiplier must be greater than 0")).toBeTruthy();
  expect(create).not.toHaveBeenCalled();
});

it("surfaces API validation errors", async () => {
  const { create } = setup();
  create.mockRejectedValue(new Error(JSON.stringify({ detail: "unknown comparison package target: WP-999" })));
  await userEvent.click(await screen.findByRole("button", { name: "Run comparison" }));
  expect(await screen.findByText("unknown comparison package target: WP-999")).toBeTruthy();
});

it("resets form, mutation and internal disclosure state when the selected run changes", async () => {
  const view = vi.fn();
  const { create, queryClient, rerender } = setup({ onViewRun: view });
  await userEvent.click(await screen.findByRole("button", { name: "Compare without AI uplift" }));
  await waitFor(() => expect(create).toHaveBeenCalled());
  await userEvent.click(screen.getByRole("button", { name: "Internal compute & cost deltas" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Comparison driver" }), "pdr_multiplier");
  const input = screen.getByRole("textbox", { name: "Comparison value" });
  await userEvent.clear(input);
  await userEvent.type(input, "9");
  rerender(panel(queryClient, makeRun("r2"), view));
  await waitFor(() => expect(screen.queryByTestId("comparison-created")).toBeNull());
  expect(screen.queryByTestId("scenario-internal")).toBeNull();
  expect((screen.getByRole("combobox", { name: "Comparison driver" }) as HTMLSelectElement).value).toBe("sfp_size_multiplier");
  expect((screen.getByRole("textbox", { name: "Comparison value" }) as HTMLInputElement).value).toBe("1");
});

it("marks sensitivity runs non-offerable and refuses chained comparisons", async () => {
  const run = makeRun("scenario-1");
  run.outputs.scenario = {
    base_run_id: "r", comparison_id: "comparison-1", driver: "no_ai", parameters: {}, use_status: "scenario_only",
  };
  setup({ run, comparisons: [comparison()] });
  expect(await screen.findByText(/this run cannot be adopted or offered/)).toBeTruthy();
  expect(screen.getByText(/scenario runs cannot be chained/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Run comparison" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Compare without AI uplift" })).toBeNull();
});

it("uses the selected-run View callback for an existing comparison", async () => {
  const view = vi.fn();
  setup({ comparisons: [comparison()], onViewRun: view });
  const card = (await screen.findByText(/Comparison comparison-1; row row-1/)).closest("[data-testid='comparison-card']")!;
  await userEvent.click(within(card as HTMLElement).getByRole("button", { name: "View scenario run" }));
  expect(view).toHaveBeenCalledWith("scenario-1");
});

it("calls every comparison and catalog API with the complete route and payload", async () => {
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
  vi.stubGlobal("fetch", fetchMock);
  await api.listAiAssumptions();
  await api.listComputePrices();
  await api.listEstimateComparisons("p");
  await api.getEstimateComparison("p", "c");
  await api.createEstimateComparison("p", { base_run_id: "r", row_id: "row-1", driver: { kind: "no_ai" } });
  expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
    "/api/v1/estimation/ai-assumptions", "/api/v1/estimation/compute-prices",
    "/api/v1/proposals/p/estimate-comparisons", "/api/v1/proposals/p/estimate-comparisons/c",
    "/api/v1/proposals/p/estimate-comparisons",
  ]);
  expect(JSON.parse(fetchMock.mock.calls[4][1].body)).toEqual({ base_run_id: "r", row_id: "row-1", driver: { kind: "no_ai" } });
  expect(fetchMock.mock.calls[4][1].method).toBe("POST");
});


it("initializes AI effect from a sole time_ratio assumption without target or parameter changes", async () => {
  const run = makeRun();
  run.outputs.ai!.adjustments[0].parameter_type = "time_ratio";
  run.outputs.ai!.adjustments[0].effect = "1.19";
  const { create } = setup({ run });
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Comparison driver" }), "ai_effect");
  const input = screen.getByRole("textbox", { name: "Comparison value" });
  await userEvent.clear(input);
  await userEvent.type(input, "1.19");
  await userEvent.click(screen.getByRole("button", { name: "Run comparison" }));
  await waitFor(() => expect(create).toHaveBeenCalledWith("p", {
    base_run_id: "r", row_id: "row-1",
    driver: { kind: "ai_effect", assumption_id: "hypothesis.3x", parameter_type: "time_ratio", effect: "1.19" },
  }));
});

it("does not substitute live v2 evidence for an archived v1 assumption", async () => {
  setup({ assumptionVersion: "hypothesis.v2" });
  expect(await screen.findByText("Evidence unavailable for archived version hypothesis.v1; the live catalog was not substituted.")).toBeTruthy();
  expect(screen.queryByText("Assumption evidence")).toBeNull();
  expect(screen.queryByText("A hypothesis, not a measured saving")).toBeNull();
});

it.each(["package_hours_multiplier", "package_wait_weeks"])("excludes SFP packages from %s targets", async (kind) => {
  setup();
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Comparison driver" }), kind);
  const target = screen.getByRole("combobox", { name: "Comparison target" });
  expect(within(target).getByRole("option", { name: "WP-002 — Review" })).toBeTruthy();
  expect(within(target).queryByRole("option", { name: "WP-001 — Core" })).toBeNull();
  expect(Array.from((target as HTMLSelectElement).options).map((option) => option.value)).toEqual(["WP-002"]);
});
