// @vitest-environment jsdom
import { afterEach, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { ChakraProvider } from "@chakra-ui/react";
import { exactDecimalProduct, exactDecimalSum, StoryPointPricing } from "./StoryPointPricing";
import type { StoryPointDeliveryBlock } from "./api/client";

const block: StoryPointDeliveryBlock = {
  id: "BLOCK-A",
  package_id: "WP-001",
  title: "Coherent outcome A",
  epic_id: "EPIC-A",
  primary_role: "senior",
  acceptance_criteria: [{ id: "AC-201", statement: "Outcome A is accepted end to end.", verification: "Reviewed outcome demonstration" }],
  dependencies: [],
  story_points: "15",
  hours: "100",
  tasks: [{
    id: "JIRA-1",
    requirement_ids: ["R-001"],
    title: "Reviewed task 1",
    primary_role: "senior",
    coverage_key: "functional.build",
    story_points: "10",
    hours_per_story_point: "4",
    hours: "40",
    acceptance_criteria: [{ id: "AC-101", statement: "Task 1 satisfies its reviewed outcome.", verification: "Reviewed acceptance test" }],
    dependencies: [],
    evidence_basis: {
      status: "judgment",
      note: "Reviewed task-specific rate evidence for JIRA-1.",
      sources: [{ source_id: "reviewed-jira-plan", title: "Reviewed Jira plan", locator: "tasks/JIRA-1", excerpt: "Task rate and basis reviewed together." }],
    },
  }, {
    id: "JIRA-2",
    requirement_ids: ["R-001"],
    title: "Reviewed task 2",
    primary_role: "engineer_qa",
    coverage_key: "functional.test",
    story_points: "5",
    hours_per_story_point: "12",
    hours: "60",
    acceptance_criteria: [{ id: "AC-102", statement: "Task 2 satisfies its reviewed outcome.", verification: "Reviewed integration test" }],
    dependencies: ["JIRA-1"],
    evidence_basis: { status: "judgment", note: "QA rate reviewed with the supporting effort.", sources: [] },
  }],
};

function renderPricing(hours = "100", capHours: string | null = "100") {
  return render(
    <ChakraProvider>
      <StoryPointPricing blocks={[{ ...block, hours }]} capHours={capHours} />
    </ChakraProvider>,
  );
}

afterEach(cleanup);

it("shows block and task acceptance, exact rates, dependencies and evidence with an exact-cap indicator", () => {
  renderPricing();
  const detail = screen.getByTestId("delivery-block-BLOCK-A");
  expect(within(detail).getByText("Within 100-hour cap")).toBeTruthy();
  expect(within(detail).getByText("15 story points · 100 hours")).toBeTruthy();
  expect(within(detail).getByText("JIRA-1 — Reviewed task 1")).toBeTruthy();
  expect(within(detail).getByText("JIRA-2 — Reviewed task 2")).toBeTruthy();
  expect(within(detail).getByText(/AC-101: Task 1 satisfies its reviewed outcome/)).toBeTruthy();
  expect(within(detail).getByText(/AC-201: Outcome A is accepted end to end/)).toBeTruthy();
  expect(within(detail).getByText(/Reviewed task-specific rate evidence for JIRA-1/)).toBeTruthy();
  expect(within(detail).getByText(/tasks\/JIRA-1/)).toBeTruthy();
  expect(within(detail).getAllByText("Dependencies: JIRA-1")).toHaveLength(1);
});

it("marks an oversized block without changing its engine-provided totals", () => {
  renderPricing("100.0000000000000000000000000001");
  expect(screen.getByText("Over 100-hour cap")).toBeTruthy();
  expect(screen.getByText("15 story points · 100.0000000000000000000000000001 hours")).toBeTruthy();
});

it("keeps decimal display arithmetic exact and renders nothing without blocks", () => {
  expect(exactDecimalProduct("0.1", "0.2")).toBe("0.02");
  expect(exactDecimalSum(["999999999999999999999999.99", "0.01", "1e-30"])).toBe("1000000000000000000000000.000000000000000000000000000001");
  const { container } = render(<ChakraProvider><StoryPointPricing blocks={[]} capHours="100" /></ChakraProvider>);
  expect(container.textContent).toBe("");
});
