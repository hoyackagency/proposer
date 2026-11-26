// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { AgentRun, api, ProposalDetail, Quote } from "../api/client";
import { ProposalCards } from "./ProposalCards";
import { ProposalReview } from "./ProposalReview";

const proposal = (over: Partial<ProposalDetail> = {}) => ({
  id: "p", client_id: "c", title: "Acme portal rebuild", project_name: "Portal", status: "draft", version: "1.0",
  input_mode: "smartform", proposal_template: "default", msa_template: "MSA-2026.md", campaign_ids_json: "[]",
  pricing_method: "fixed_price", client: { id: "c", company_name: "Acme Co" }, qa_records: [], pricing: [],
  documents: [{ id: "d1", format: "pdf", filename: "acme.pdf", created_at: "2026-11-01T00:00:00Z", superseded_by: null }],
  campaigns: [], ...over,
}) as unknown as ProposalDetail;

const run = (over: Partial<AgentRun> = {}): AgentRun => ({
  id: "r1", proposal_id: "p", agent_name: "proposal-writer", input_json: "{}", output_json: '{"pricing":"x"}',
  model_used: "m", status: "completed", created_at: "2026-11-01T00:00:00Z", ...over,
});

const quote = {
  lines: [{ id: "l1", name: "Hosting", billing: "monthly", quantity: 1, unit: "site", unit_price: 200, amount: 200, periods: 12, contract_value: 2400, scope_ref: "Production hosting", optional: true }],
  totals: { contract_value: 12400, due_at_signing: 3000, one_time_total: 10000, monthly_recurring: 200, annual_recurring: 0, first_year_total: 12400 },
  terms: {}, presets: [],
} as unknown as Quote;

const view = () => (
  <ChakraProvider>
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <ProposalReview proposalId="p" fullWorkspaceHref="/proposals/p?view=full" />
      </MemoryRouter>
    </QueryClientProvider>
  </ChakraProvider>
);

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("shows the proposal, its preview and a link to the PDF", async () => {
  vi.spyOn(api, "proposal").mockResolvedValue(proposal());
  vi.spyOn(api, "latestProposalWriterRun").mockResolvedValue(run());
  render(view());
  expect(await screen.findByRole("heading", { name: "Acme portal rebuild" })).toBeTruthy();
  expect(screen.getByText("Acme Co · Portal")).toBeTruthy();
  expect(await screen.findByTitle("Readable proposal preview")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open PDF" })).toBeTruthy();
  expect(screen.getByRole("link", { name: /full workspace/ }).getAttribute("href")).toBe("/proposals/p?view=full");
});

it("says so when there is no draft to read", async () => {
  vi.spyOn(api, "proposal").mockResolvedValue(proposal({ documents: [] }));
  vi.spyOn(api, "latestProposalWriterRun").mockRejectedValue(new Error("not found"));
  render(view());
  expect(await screen.findByText(/no draft yet/)).toBeTruthy();
  expect(screen.queryByTitle("Readable proposal preview")).toBeNull();
});

it("changes the status as soon as one is picked", async () => {
  vi.spyOn(api, "proposal").mockResolvedValue(proposal());
  vi.spyOn(api, "latestProposalWriterRun").mockResolvedValue(run());
  const update = vi.spyOn(api, "updateProposal").mockResolvedValue(proposal({ status: "sent" }));
  render(view());
  await userEvent.selectOptions(await screen.findByLabelText("Proposal status"), "sent");
  await waitFor(() => expect(update).toHaveBeenCalledWith("p", { status: "sent" }));
});

it("shows the quote totals and lines on the Quote tab", async () => {
  vi.spyOn(api, "proposal").mockResolvedValue(proposal());
  vi.spyOn(api, "latestProposalWriterRun").mockResolvedValue(run());
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  render(view());
  await userEvent.click(await screen.findByRole("tab", { name: "Quote" }));
  expect((await screen.findAllByText("$12,400.00")).length).toBe(2); // contract value and first year
  expect(screen.getByText("Hosting")).toBeTruthy();
  expect(screen.getByText(/Monthly · 1 site × \$200\.00 · 12 periods = \$2,400\.00/)).toBeTruthy();
  expect(screen.getByText("optional")).toBeTruthy();
});

it("lists proposals as cards that open and change status", async () => {
  const onOpen = vi.fn(), onStatusChange = vi.fn();
  render(
    <ChakraProvider>
      <ProposalCards proposals={[proposal()]} clientName={() => "Acme Co"} campaignNames={() => "None"} onOpen={onOpen} onStatusChange={onStatusChange} />
    </ChakraProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: /Acme portal rebuild/ }));
  expect(onOpen).toHaveBeenCalledWith("p");
  await userEvent.selectOptions(screen.getByLabelText("Status of Acme portal rebuild"), "accepted");
  expect(onStatusChange).toHaveBeenCalledWith("p", "accepted");
  expect(onOpen).toHaveBeenCalledTimes(1);
});
