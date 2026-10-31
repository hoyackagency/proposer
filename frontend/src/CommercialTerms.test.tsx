// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { CommercialTerms } from "./CommercialTerms";
import { api, Proposal } from "./api/client";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
for (const terms of [
  {type: "deposit_monthly", advance_percent:20, net_days:30, review_days:null, monthly_ceiling:1000},
  {type: "monthly_fee", advance_percent:0, net_days:15, review_days:null, monthly_amount:5000, term_months:6, monthly_ceiling:5500},
  {type: "upwork_hourly", advance_percent:0, net_days:null, review_days:null, weekly_hours_limit:15},
]) for (const field of ["support", "experience"]) it(`round-trips ${terms.type} on ${field}-only save`, async () => {
  let stored = {id:"proposal", support_annual_percent:0, payment_terms:terms, experience:{pinned:[],excluded:[]}} as unknown as Proposal;
  const save = vi.spyOn(api, "updateProposal").mockImplementation(async (_id, payload) => {
    stored = JSON.parse(JSON.stringify({...stored, ...payload}));
    if (stored.payment_terms?.type === "monthly_fee" && (!stored.payment_terms.monthly_amount || !stored.payment_terms.term_months)) throw Error("monthly_fee requires amount and term");
    return stored;
  });
  const client = new QueryClient();
  const view = (proposal: Proposal) => <ChakraProvider><QueryClientProvider client={client}><CommercialTerms proposal={proposal} onSaved={() => {}} /></QueryClientProvider></ChakraProvider>;
  const rendered = render(view(stored));
  const user = userEvent.setup();
  if (field === "support") await user.type(screen.getByLabelText(/Ongoing support/), "5");
  else await user.type(screen.getByLabelText(/pinned ids/), "sage-expertise");
  await user.click(screen.getByRole("button", {name:"Save Commercial Terms"}));
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  expect(stored.payment_terms).toEqual(terms);
  rendered.rerender(view(stored));
  expect((screen.getByLabelText("Payment terms") as HTMLSelectElement).value).toBe(terms.type);
});

it("clears fee-only facts and the monthly ceiling on an intentional type change", async () => {
  const proposal = {id:"proposal", payment_terms:{type:"monthly_fee", monthly_amount:5000, term_months:6, monthly_ceiling:5500}} as Proposal;
  const save = vi.spyOn(api, "updateProposal").mockResolvedValue(proposal);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient()}><CommercialTerms proposal={proposal} onSaved={() => {}} /></QueryClientProvider></ChakraProvider>);
  const user = userEvent.setup();
  await user.selectOptions(screen.getByLabelText("Payment terms"), "net");
  await user.click(screen.getByRole("button", {name:"Save Commercial Terms"}));
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  expect(save.mock.calls[0][1].payment_terms).toMatchObject({type:"net", monthly_amount:null, term_months:null, monthly_ceiling:null});
});

it("offers Upwork hourly with a weekly hour limit and no advance or net days", async () => {
  const proposal = {id:"proposal", payment_terms:{type:"deposit_monthly", advance_percent:20, net_days:30}} as Proposal;
  const save = vi.spyOn(api, "updateProposal").mockResolvedValue(proposal);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient()}><CommercialTerms proposal={proposal} onSaved={() => {}} /></QueryClientProvider></ChakraProvider>);
  const user = userEvent.setup();
  expect(screen.queryByLabelText("Weekly hour limit")).toBeNull();
  await user.selectOptions(screen.getByLabelText("Payment terms"), "upwork_hourly");
  expect((screen.getByPlaceholderText("Advance %") as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByPlaceholderText("Net days") as HTMLInputElement).disabled).toBe(true);
  await user.type(screen.getByLabelText("Weekly hour limit"), "20");
  await user.click(screen.getByRole("button", {name:"Save Commercial Terms"}));
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  expect(save.mock.calls[0][1].payment_terms).toMatchObject({type:"upwork_hourly", weekly_hours_limit:20, monthly_ceiling:null});
});
