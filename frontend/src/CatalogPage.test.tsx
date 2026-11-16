// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { CatalogPage } from "./CatalogPage";
import { api, CatalogItem } from "./api/client";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const item: CatalogItem = {
  id: "i1", sku: "MON-1", name: "Monitoring", description: "", kind: "recurring_service", unit: "device", billing: "monthly",
  unit_price: 25, unit_cost: 10, taxable: false, default_term_months: null, deposit_included: true, active: true, source: "manual",
  created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z",
};

function mount() {
  return render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><CatalogPage /></QueryClientProvider></ChakraProvider>);
}

it("limits the billing choices to the ones the kind allows", async () => {
  vi.spyOn(api, "catalogItems").mockResolvedValue([]);
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "+ New Item" }));
  const drawer = await screen.findByRole("dialog");
  const billing = within(drawer).getByLabelText("Billing") as HTMLSelectElement;
  expect([...billing.options].map((o) => o.value)).toEqual(["monthly", "quarterly", "semiannual", "annual"]);
  await user.selectOptions(within(drawer).getByLabelText("Kind"), "physical_good");
  expect([...billing.options].map((o) => o.textContent)).toEqual(["One-time"]);
  expect(billing.value).toBe("one_time");
});

it("filters by kind and toggles an item's active flag", async () => {
  const list = vi.spyOn(api, "catalogItems").mockResolvedValue([item]);
  const update = vi.spyOn(api, "updateCatalogItem").mockResolvedValue({ ...item, active: false });
  mount();
  const user = userEvent.setup();
  expect(await screen.findByText("Monitoring")).toBeTruthy();
  await user.selectOptions(screen.getByLabelText("Kind"), "usage");
  await waitFor(() => expect(list).toHaveBeenLastCalledWith({ kind: "usage", q: "", active: true }));
  await user.click(screen.getByLabelText("Active: Monitoring"));
  await waitFor(() => expect(update).toHaveBeenCalledWith("i1", { active: false }));
});

it("saves only the changed fields and clears a cleared cost with null", async () => {
  vi.spyOn(api, "catalogItems").mockResolvedValue([item]);
  const update = vi.spyOn(api, "updateCatalogItem").mockResolvedValue(item);
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Edit" }));
  const drawer = await screen.findByRole("dialog");
  await user.click(within(drawer).getByRole("button", { name: "More options" }));
  await user.clear(within(drawer).getByLabelText(/Internal cost per unit/));
  await user.clear(within(drawer).getByLabelText(/^Price/));
  await user.type(within(drawer).getByLabelText(/^Price/), "30");
  await user.click(within(drawer).getByRole("button", { name: "Save Changes" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("i1", { unit_price: 30, unit_cost: null }));
});

it("the inactive switch is labelled for what it shows: inactive items only", async () => {
  const list = vi.spyOn(api, "catalogItems").mockResolvedValue([]);
  mount();
  const user = userEvent.setup();
  expect(screen.queryByText("Show inactive")).toBeNull();
  await user.click(screen.getByLabelText("Inactive only"));
  await waitFor(() => expect(list).toHaveBeenLastCalledWith({ kind: undefined, q: "", active: false }));
});
