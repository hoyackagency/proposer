// @vitest-environment jsdom
import { afterEach, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { EngineCoverage } from "./EngineCoverage";
import type { EngineRun } from "./api/client";

const outputs = {
  packages: [
    { package_id: "WP-001", title: "Core build", package_class: "functional", method: "sfp_parametric", rationale: "Sized from the requirements",
      alternatives_rejected: [{ method: "analogy", reason: "no close comparable" }], r_ids: ["R1"], coverage: ["build"], base_hours: "420",
      evidence_status: "inferred", size_sfp: "60", cohort_id: "c1" },
    { package_id: "WP-002", title: "Migration", package_class: "functional", method: "analogy", rationale: "Prior migration", r_ids: ["R2"],
      coverage: ["build"], base_hours: "80", evidence_status: "judgment" },
  ],
  coverage: {
    lane: "commercial",
    cells: [
      { coverage_key: "build", scope: "R1", owner: "WP-001", source: "benchmark" },
      { coverage_key: "build", scope: "R2", owner: "WP-002", source: "package" },
    ],
    issues: [
      { code: "gap", severity: "warn", coverage_key: "test", scope: "R1", package_ids: [], message: "test is not covered" },
      { code: "duplicate_owner", severity: "block", coverage_key: "deploy", scope: "R2", package_ids: ["WP-001", "WP-002"], message: "both own deploy" },
      { code: "incremental_overlap", severity: "warn", coverage_key: "design", scope: "R1", package_ids: ["WP-001", "WP-002"], message: "incremental" },
      { code: "excluded", severity: "info", coverage_key: "training", scope: "*", package_ids: [], message: "training is excluded at *; responsibility: client. Out of scope" },
    ],
  },
  benchmarks: {
    decision: { status: "selected", selected: "c1", reason: "closest cohort", normalization: { from_unit: "SFP", to_unit: "UFP", factor: "1", evidence_status: "judgment" } },
    assessments: [
      { cohort_id: "c1", eligible: true, reasons: [] },
      { cohort_id: "c2", eligible: false, reasons: ["size outside range"] },
    ],
  },
  internal: {
    rows: [],
    economics: [{ row_id: "ok", status: "calculated", reason: null, sell_unit: "151.00", delivery_cost: "9000.00", price: "15000.00", margin: "0.4", markup: "0.67" }],
    economics_note: "internal only",
  },
};
const run = (over: Record<string, unknown> = {}) => ({ id: "r", outputs: { ...outputs, ...over } }) as unknown as EngineRun;
const show = (r: EngineRun) => render(<ChakraProvider><EngineCoverage run={r} /></ChakraProvider>);
afterEach(cleanup);

it("renders legacy note without packages", () => {
  show(run({ packages: undefined, coverage: undefined, benchmarks: undefined }));  // a legacy run has no ledger
  expect(screen.getByText("No work packages: legacy estimate")).toBeTruthy();
});

it("renders packages, gap and overlap badges", async () => {
  show(run());
  expect(screen.getByText("Core build")).toBeTruthy();
  expect(screen.getByText("420")).toBeTruthy();
  expect(screen.getByText("gap")).toBeTruthy();
  expect(screen.getByText("overlap")).toBeTruthy();
  expect(screen.getByText("incremental")).toBeTruthy();
  expect(screen.getByText("R1: benchmark")).toBeTruthy();
  expect(screen.getByText("R2: WP-002")).toBeTruthy();
  await userEvent.click(screen.getByText("Rejected alternatives"));
  expect(screen.getByText(/no close comparable/)).toBeTruthy();
});

it("shows excluded responsibility", () => {
  show(run());
  expect(screen.getByText("excluded")).toBeTruthy();
  expect(screen.getByText(/responsibility: client/)).toBeTruthy();
});

it("shows assessments with reasons", () => {
  show(run());
  expect(screen.getByText("SFP→UFP factor 1, judgment")).toBeTruthy();
  const row = screen.getByText("c2").closest("tr")!;
  expect(within(row).getByText("size outside range")).toBeTruthy();
  expect(within(row).getByText("no")).toBeTruthy();
});

it("economics hidden until disclosure opened", async () => {
  show(run());
  expect(screen.queryByText("151.00")).toBeNull();
  expect(screen.queryByText("9000.00")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Internal economics" }));
  expect(screen.getByText("151.00")).toBeTruthy();
  expect(screen.getByText("9000.00")).toBeTruthy();
});

it("lists requirement issues without a coverage key under the ledger", () => {
  const issues = [
    ...outputs.coverage.issues,
    { code: "requirement_out_of_scope", severity: "block", coverage_key: null, scope: "R3", package_ids: ["WP-004"], message: "requirement R3 in WP-004 is withdrawn" },
    { code: "requirement_unsized", severity: "block", coverage_key: null, scope: "R4", package_ids: ["WP-001"], message: "R4 is in the SFP package WP-001 but has no identified functions; size it or move it to another package" },
    { code: "requirement_unowned", severity: "block", coverage_key: null, scope: "R5", package_ids: [], message: "in-scope requirement R5 is owned by no functional package" },
  ];
  show(run({ coverage: { ...outputs.coverage, issues } }));
  const list = screen.getByTestId("coverage-issues");
  expect(within(list).getByText("requirement R3 in WP-004 is withdrawn")).toBeTruthy();
  expect(within(list).getByText(/R4 is in the SFP package WP-001/)).toBeTruthy();
  expect(within(list).getByText(/R5 is owned by no functional package/)).toBeTruthy();
  expect(within(list).getAllByText("block")).toHaveLength(3);
  expect(within(list).queryByText("test is not covered")).toBeNull();
});

it("shows the ledger and its issues for a run the ledger stopped", () => {
  const issues = [{ code: "requirement_double_owned", severity: "block", coverage_key: null, scope: "R2", package_ids: ["WP-001", "WP-002"], message: "requirement R2 is owned by WP-001 and WP-002" }];
  show(run({ packages: undefined, coverage: { ...outputs.coverage, issues } }));
  expect(screen.queryByText("No work packages: legacy estimate")).toBeNull();
  expect(within(screen.getByTestId("coverage-issues")).getByText("requirement R2 is owned by WP-001 and WP-002")).toBeTruthy();
});

it("shows no issues list when every issue has a coverage key", () => {
  show(run());
  expect(screen.queryByTestId("coverage-issues")).toBeNull();
});
