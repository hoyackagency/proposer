// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EngineCalculations } from "./EngineCalculations";
import { api, type CalculationNode, type EngineRun } from "./api/client";

const node = (id: string, over: Partial<CalculationNode> = {}): CalculationNode => ({
  node_id: id, formula_id: "f", inputs: [], output: { value: "10", unit: "h" }, display: null,
  evidence_status: "measured", use_status: null, calibration_status: null, note: null, ...over,
});
const total = node("effort.total.P70", {
  output: { value: "120", unit: "h" },
  inputs: [{ name: "base", value: "100", unit: "h", from_node: "effort.base_total", constant_id: null, assertion_id: null }],
});
const base = node("effort.base_total", {
  evidence_status: "judgment", output: { value: "100", unit: "h" },
  inputs: [{ name: "rate", value: "5", unit: null, from_node: null, constant_id: "c1", assertion_id: null }],
});
const run = (over: Partial<EngineRun> = {}) => ({
  id: "r", baseline_id: "b1", legacy_evidence_status: "traced", ...over,
}) as EngineRun;

const tree = (runId: string) => (
  <ChakraProvider>
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <EngineCalculations key={runId} proposalId="p" runId={runId} />
    </QueryClientProvider>
  </ChakraProvider>
);

function setup(opts: { runOver?: Partial<EngineRun>; trace?: "recorded" | "not_recorded" | "altered"; offer?: boolean } = {}) {
  vi.spyOn(api, "engineRun").mockResolvedValue(run(opts.runOver));
  vi.spyOn(api, "estimateBaseline").mockResolvedValue({ id: "b1", purpose: "bid", revision: 2, status: "frozen" });
  vi.spyOn(api, "engineOfferStatus").mockResolvedValue({
    offer: opts.offer === false ? null : { run_id: "r", row_id: "x" }, stale_reason: null, applies: true, draft_run_mismatch: false, milestones: [],
    findings: [
      { code: "A", severity: "block", message: "Blocking thing", ids: [] },
      { code: "B", severity: "warn", message: "Warning thing", ids: [] },
      { code: "C", severity: "info", message: "Info thing", ids: [] },
    ],
  });
  vi.spyOn(api, "engineRunCalculations").mockImplementation(async (_p, _r, nodeId) => {
    if (opts.trace === "not_recorded") return { total: 0, offset: 0, nodes: [], reconciliation: [], trace_status: "not_recorded" };
    if (opts.trace === "altered") {
      return { total: 0, offset: 0, nodes: [], reconciliation: [], trace_status: "altered",
               reason: "the stored trace no longer matches its recorded sha256" };
    }
    const n = nodeId === "effort.base_total" ? base : total;
    return { total: 2, offset: 0, nodes: [n], reconciliation: [], trace_status: "recorded", node: { ...n, children: [] } };
  });
  return render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <EngineCalculations proposalId="p" runId="r" />
      </QueryClientProvider>
    </ChakraProvider>,
  );
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("drills from total P70 to base total and back via the breadcrumb", async () => {
  setup();
  await userEvent.click(await screen.findByRole("button", { name: "Why this number?" }));
  await userEvent.click(await screen.findByRole("button", { name: "effort.base_total" }));
  expect(await screen.findByText("rate")).toBeTruthy();
  expect(screen.getByText("judgment")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "effort.total.P70" }));
  expect(await screen.findByRole("button", { name: "effort.base_total" })).toBeTruthy();
  expect(screen.queryByText("rate")).toBeNull();
});

it("shows the baseline, legacy status and findings by severity", async () => {
  setup();
  expect(await screen.findByText("bound: bid, revision 2, frozen")).toBeTruthy();
  expect(await screen.findByText("Blocking thing")).toBeTruthy();
  expect(screen.getByText("Warning thing")).toBeTruthy();
  expect(screen.getByText("Info thing")).toBeTruthy();
  expect(screen.getByTestId("finding-block").textContent).toContain("Blocking thing");
  expect(screen.getByTestId("finding-warn").textContent).toContain("Warning thing");
  expect(screen.getByTestId("finding-info").textContent).toContain("Info thing");
});

it("says so when the run is not bound and the findings are not available", async () => {
  setup({ runOver: { baseline_id: null }, offer: false });
  expect(await screen.findByText("not bound")).toBeTruthy();
  expect(screen.queryByText("Blocking thing")).toBeNull();
});

it("explains a legacy run without a trace", async () => {
  setup({ trace: "not_recorded" });
  expect(await screen.findByText("This run predates calculation traces.")).toBeTruthy();
});

it("says when the stored trace cannot be trusted", async () => {
  setup({ trace: "altered" });
  expect(await screen.findByText(/no longer matches its recorded sha256/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Why this number?" })).toBeNull();
});

it("shows verify and replay status text", async () => {
  setup();
  vi.spyOn(api, "verifyEngineRun").mockResolvedValue({ status: "intact", mismatches: [] });
  vi.spyOn(api, "replayEngineRun").mockResolvedValue({ status: "differs", reason: null, basis: null, recorded_sha256: "a", replayed_sha256: "b", differences: [] });
  await userEvent.click(await screen.findByRole("button", { name: "Verify" }));
  expect(await screen.findByText("intact")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Replay" }));
  expect(await screen.findByText("differs")).toBeTruthy();
});

it("resets drill path and verify/replay text when the run changes", async () => {
  const { rerender } = setup();
  vi.spyOn(api, "verifyEngineRun").mockResolvedValue({ status: "intact", mismatches: [] });
  await userEvent.click(await screen.findByRole("button", { name: "Why this number?" }));
  await userEvent.click(await screen.findByRole("button", { name: "effort.base_total" }));
  await userEvent.click(screen.getByRole("button", { name: "Verify" }));
  expect(await screen.findByText("intact")).toBeTruthy();
  rerender(tree("r2"));
  expect(await screen.findByRole("button", { name: "Why this number?" })).toBeTruthy();
  expect(screen.queryByText("intact")).toBeNull();
  expect(screen.queryByText("rate")).toBeNull();
});
