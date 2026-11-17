// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { GOV_QUOTE_NOTE, QuotePanel } from "./QuotePanel";
import { api, HttpError, Proposal, Quote, QuoteLine } from "./api/client";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const terms = { term_months: 12, renewal: "renew", deposit_basis: "labor_only", deposit_period: null } as const;
const base = { description: "", unit: "each", taxable: false, deposit_included: true, optional: false, quantity_basis: "manual", clin: null, periods: null, term_months: null };
const labor: QuoteLine = { ...base, id: null, kind: "labor", name: "Build", billing: "one_time", quantity: 1, unit_price: 5000, unit_cost: null, amount: 5000, contract_value: 5000, scope_ref: "Milestone 1" };
const stored: QuoteLine = { ...base, id: "line-1", kind: "recurring_service", name: "Monitoring", billing: "monthly", quantity: 2, unit_price: 100, unit_cost: 40, amount: 200, term_months: 12, periods: 12, contract_value: 2400, scope_ref: "Ops" };
const second: QuoteLine = { ...base, id: "line-2", kind: "one_time_fee", name: "Setup", billing: "one_time", quantity: 1, unit_price: 300, unit_cost: null, amount: 300, contract_value: 300, scope_ref: "Onboarding" };
const quote: Quote = {
  lines: [labor, stored, second],
  terms,
  totals: { labor_total: 5000, one_time_lines: 300, one_time_total: 5300, monthly_recurring: 200, annual_recurring: 2400, first_year_total: 7700, contract_value: 7700, term_months: 12, labor_deposit: 1000, lines_deposit: 0, due_at_signing: 1000, advance_percent: 20, has_taxable: false },
  presets: [{ label: "Managed service, first month up front", terms: { term_months: 12, renewal: "renew", deposit_basis: "recurring_periods", deposit_period: "month" } }],
};
const proposal = { id: "p1", proposal_template: "default" } as Proposal;

function mount(p: Proposal = proposal) {
  return render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><QuotePanel proposal={p} /></QueryClientProvider></ChakraProvider>);
}

it("shows a gov proposal disabled with one line and calls no quote route", () => {
  const read = vi.spyOn(api, "quote");
  const add = vi.spyOn(api, "addQuoteLine");
  mount({ id: "g1", proposal_template: "gov" } as Proposal);
  expect(screen.getByText(GOV_QUOTE_NOTE)).toBeTruthy();
  expect(read).not.toHaveBeenCalled();
  expect(add).not.toHaveBeenCalled();
});

it("prints the API's totals and marks labor rows as from pricing, with cost only in the internal column", async () => {
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  vi.spyOn(api, "quoteVersions").mockResolvedValue([]);
  mount();
  expect(await screen.findByText("Due at signing")).toBeTruthy();
  expect(screen.getByText("$1,000.00")).toBeTruthy();
  expect(screen.getAllByText("$7,700.00")).toHaveLength(2);
  expect(screen.getByText("from pricing")).toBeTruthy();
  expect(screen.getByText("$40.00 · 60%")).toBeTruthy();
  expect(screen.queryByLabelText("Optional: Build")).toBeNull();
});

it("edits a line by sending only the changed field, and an explicit null when a cost is cleared", async () => {
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  vi.spyOn(api, "quoteVersions").mockResolvedValue([]);
  const update = vi.spyOn(api, "updateQuoteLine").mockResolvedValue({} as never);
  const draftSave = vi.spyOn(api, "updateProposal");
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByLabelText("Edit Monitoring"));
  await user.click(screen.getByRole("button", { name: "More options" }));
  await user.clear(screen.getByLabelText(/Internal cost per unit/));
  await user.click(screen.getByRole("button", { name: "Save line" }));
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
  expect(update.mock.calls[0]).toEqual(["p1", "line-1", { unit_cost: null }]);
  expect(draftSave).not.toHaveBeenCalled();
});

it("reorders stored lines with the down button", async () => {
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  vi.spyOn(api, "quoteVersions").mockResolvedValue([]);
  const reorder = vi.spyOn(api, "reorderQuoteLines").mockResolvedValue(quote);
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByLabelText("Move Monitoring down"));
  await waitFor(() => expect(reorder).toHaveBeenCalledWith("p1", ["line-2", "line-1"]));
});

it("requires Covers (scope) on an ad hoc line and shows the API's 422 in plain words", async () => {
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  vi.spyOn(api, "quoteVersions").mockResolvedValue([]);
  const add = vi.spyOn(api, "addQuoteLine").mockRejectedValue(new HttpError(422, JSON.stringify({ detail: "usage cannot be billed one_time; allowed: usage" })));
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Add a line" }));
  await user.type(screen.getByLabelText(/^Name/), "Install");
  await user.type(screen.getByLabelText(/^Unit price/), "250");
  const submit = screen.getByRole("button", { name: "Add line" }) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);
  await user.type(screen.getByLabelText(/^Covers \(scope\)/), "Site install");
  expect(submit.disabled).toBe(false);
  await user.click(submit);
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", "usage cannot be billed one_time; allowed: usage");
  expect(add.mock.calls[0][1]).toMatchObject({ name: "Install", kind: "one_time_fee", billing: "one_time", unit_price: 250, scope_ref: "Site install" });
});

it("shows the deposit period only for recurring fees up front, and saves the preset's terms", async () => {
  vi.spyOn(api, "quote").mockResolvedValue(quote);
  vi.spyOn(api, "quoteVersions").mockResolvedValue([]);
  const save = vi.spyOn(api, "setQuoteTerms").mockResolvedValue(quote);
  mount();
  const user = userEvent.setup();
  await screen.findByText("Due at signing");
  expect(screen.queryByLabelText("Paid up front")).toBeNull();
  await user.selectOptions(screen.getByLabelText("Preset"), "Managed service, first month up front");
  expect(screen.getByLabelText("Paid up front")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Save terms" }));
  await waitFor(() => expect(save).toHaveBeenCalledWith("p1", { term_months: 12, renewal: "renew", deposit_basis: "recurring_periods", deposit_period: "month" }));
  await user.selectOptions(screen.getByLabelText("Deposit basis"), "labor_only");
  expect(screen.queryByLabelText("Paid up front")).toBeNull();
});
