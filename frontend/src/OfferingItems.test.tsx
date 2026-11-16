// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { OfferingItems } from "./OfferingItems";
import { api, CatalogItem, OfferingItemDetail } from "./api/client";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const item: CatalogItem = {
  id: "i1", sku: "MON-1", name: "Monitoring", description: "", kind: "recurring_service", unit: "device", billing: "monthly",
  unit_price: 25, unit_cost: 10, taxable: false, default_term_months: null, deposit_included: true, active: true, source: "manual",
  created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z",
};
const mapping: OfferingItemDetail = {
  id: "m1", offering_id: "o1", item_id: "i1", quantity: 2, requirement: "required", position: 0, scope_note: "Prod",
  unit_price: null, term_months: null, item,
};

it("editing a mapped item locks its item choice until cleared", async () => {
  vi.spyOn(api, "offeringItems").mockResolvedValue([mapping]);
  vi.spyOn(api, "catalogItems").mockResolvedValue([item, { ...item, id: "i2", name: "Backup" }]);
  render(<ChakraProvider><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><OfferingItems offeringKey="managed_devops" /></QueryClientProvider></ChakraProvider>);
  const user = userEvent.setup();
  const select = screen.getByLabelText("Catalog item") as HTMLSelectElement;
  expect(select.disabled).toBe(false);
  await user.click(await screen.findByRole("button", { name: "Edit" }));
  await waitFor(() => expect(select.value).toBe("i1"));
  expect(select.disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "Clear" }));
  expect(select.disabled).toBe(false);
});
