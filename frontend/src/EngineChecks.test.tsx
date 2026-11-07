// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EngineChecks } from "./EngineChecks";
import { api, type EngineCheck, type EngineRun } from "./api/client";

const check = (over: Partial<EngineCheck> = {}): EngineCheck => ({
  id: "c1", run_id: "r", method: "analogy", author: "ceo", independence: "independent", shared_inputs: [], total_hours: "90",
  primary_p50_hours: "100", divergence: "0.3", threshold: "0.2", status: "divergent", state: "divergent_unreconciled",
  channel: "mcp", created_at: "2026-01-01T00:00:00Z", latest_reconciliation: null, ...over,
});
const run = (internal?: unknown) => ({ id: "r", outputs: { internal } }) as unknown as EngineRun;
const diagnostic = { independence: "correlated_diagnostic", rho: "0.5", mean: "100", sigma: "10", percentiles: { P50: "99" }, note: "derived from this run" };

function setup(opts: { checks?: EngineCheck[]; r?: EngineRun; offered?: boolean } = {}) {
  vi.spyOn(api, "listEngineChecks").mockResolvedValue(opts.checks ?? []);
  vi.spyOn(api, "getEngineRunFindings").mockResolvedValue({
    run_id: "r", offered: opts.offered ?? false,
    findings: [{ code: "B", severity: "block", message: "Blocking thing", ids: [] }, { code: "W", severity: "warn", message: "Warning thing", ids: [] }, { code: "I", severity: "info", message: "Info thing", ids: [] }],
  });
  return render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <EngineChecks proposalId="p" run={opts.r ?? run()} />
      </QueryClientProvider>
    </ChakraProvider>,
  );
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("labels correlated diagnostic as not independent", async () => {
  setup({ r: run({ correlated_diagnostic: diagnostic }) });
  expect(await screen.findByText("Correlated diagnostic: not independent")).toBeTruthy();
});

it("reconcile posts explanation and action and refetches", async () => {
  const post = vi.spyOn(api, "reconcileEngineCheck").mockResolvedValue({} as never);
  setup({ checks: [check()] });
  const list = vi.mocked(api.listEngineChecks);
  expect(await screen.findByText("Independent")).toBeTruthy();
  const before = list.mock.calls.length;
  await userEvent.type(screen.getByRole("textbox", { name: "Reconciliation explanation" }), "  vendor quote differs  ");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Reconciliation action" }), "revise_primary");
  await userEvent.click(screen.getByRole("button", { name: "Reconcile" }));
  await waitFor(() => expect(post).toHaveBeenCalledWith("p", "c1", { explanation: "vendor quote differs", action: "revise_primary" }));
  await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(before));
});

it("offers no reconcile form on a within-threshold check", async () => {
  setup({ checks: [check({ state: "within_threshold", status: "within_threshold" })] });
  expect(await screen.findByText(/divergence 0.3/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Reconcile" })).toBeNull();
});

it("shows findings for a non-offered run", async () => {
  setup({ offered: false });
  expect(await screen.findByText("Warning thing")).toBeTruthy();
  expect(screen.getByTestId("finding-block").textContent).toContain("Blocking thing");
  expect(screen.getByTestId("finding-warn").textContent).toContain("Warning thing");
  expect(screen.getByTestId("finding-info").textContent).toContain("Info thing");
  expect(screen.queryByText(/offered run only/)).toBeNull();
});
