import { describe, expect, it } from "vitest";
import { matchesProposalFilter, ProposalFilterRow } from "./proposalFilter";

const row: ProposalFilterRow = {
  title: "Customer Portal Rebuild",
  project_name: "Phoenix",
  status: "sent",
  clientName: "Acme Corp",
  campaignNames: "Greenfield build",
};

describe("matchesProposalFilter", () => {
  it("matches everything with an empty filter", () => {
    expect(matchesProposalFilter(row, { query: "  ", status: "" })).toBe(true);
  });

  it("matches title, client, campaign and project name case-insensitively", () => {
    for (const query of ["portal", "ACME", "greenfield", "phoenix"]) {
      expect(matchesProposalFilter(row, { query, status: "" })).toBe(true);
    }
  });

  it("requires every word to match somewhere", () => {
    expect(matchesProposalFilter(row, { query: "acme portal", status: "" })).toBe(true);
    expect(matchesProposalFilter(row, { query: "acme mobile", status: "" })).toBe(false);
  });

  it("filters by status", () => {
    expect(matchesProposalFilter(row, { query: "", status: "sent" })).toBe(true);
    expect(matchesProposalFilter(row, { query: "acme", status: "draft" })).toBe(false);
  });
});
