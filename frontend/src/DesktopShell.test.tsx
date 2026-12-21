// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { MemoryRouter } from "react-router-dom";
import { AccountContext, type Account } from "./auth/account";
import { DesktopShell } from "./DesktopShell";

afterEach(() => { cleanup(); });

const view = (account: Account | null) => (
  <ChakraProvider>
    <MemoryRouter initialEntries={["/proposals/abc"]}>
      <AccountContext.Provider value={account}>
        <DesktopShell><p>page</p></DesktopShell>
      </AccountContext.Provider>
    </MemoryRouter>
  </ChakraProvider>
);

it("puts who is signed in and the Sign out in the sidebar, not above the frame", async () => {
  const signOut = vi.fn();
  render(view({ email: "ana@acme.test", workspace: "acme", role: "member", signOut }));
  const sidebar = screen.getByRole("complementary");
  expect(within(sidebar).getByText("ana@acme.test")).toBeTruthy();
  expect(within(sidebar).getByText("acme · member")).toBeTruthy();
  expect(within(sidebar).getByRole("link", { name: "Proposals" }).className).toContain("active");
  await userEvent.click(within(sidebar).getByRole("button", { name: "Sign out" }));
  expect(signOut).toHaveBeenCalled();
  expect(screen.getByText("page")).toBeTruthy();
});

it("has no account line or Sign out in a build without sign-in", () => {
  render(view(null));
  expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
});

it("opens the same sections from the top bar's menu, for widths without the sidebar", async () => {
  render(view(null));
  expect(screen.getByText(/\/ Proposals/)).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
  const drawer = await screen.findByRole("dialog");
  for (const name of ["Dashboard", "Proposals", "Clients", "Campaigns", "Catalog", "Contracts", "Agents", "Settings", "Company Profile"]) {
    expect(within(drawer).getByRole("link", { name })).toBeTruthy();
  }
});
