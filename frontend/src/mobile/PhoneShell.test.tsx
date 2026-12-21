// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { MemoryRouter } from "react-router-dom";
import { AccountContext } from "../auth/account";
import { PhoneShell } from "./PhoneShell";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const view = (path: string) => (
  <ChakraProvider>
    <MemoryRouter initialEntries={[path]}>
      <PhoneShell><p>page</p></PhoneShell>
    </MemoryRouter>
  </ChakraProvider>
);

it("puts the main sections on the bottom bar and marks the open one", () => {
  render(view("/proposals/abc"));
  const bar = screen.getByRole("navigation", { name: "Sections" });
  expect([...bar.querySelectorAll("a")].map((link) => link.textContent)).toEqual(["Dashboard", "Proposals", "Clients"]);
  expect(screen.getByRole("link", { name: "Proposals" }).className).toContain("active");
  expect(screen.getByText("page")).toBeTruthy();
});

it("opens the other sections from More", async () => {
  render(view("/dashboard"));
  expect(screen.queryByRole("link", { name: "Catalog" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "More" }));
  for (const name of ["Campaigns", "Catalog", "Contracts", "Agents", "Settings", "Company Profile"]) {
    expect(await screen.findByRole("link", { name })).toBeTruthy();
  }
});

it("says so while there is no connection", () => {
  const onLine = vi.spyOn(navigator, "onLine", "get").mockReturnValue(true);
  render(view("/dashboard"));
  expect(screen.queryByRole("status")).toBeNull();
  onLine.mockReturnValue(false);
  act(() => { window.dispatchEvent(new Event("offline")); });
  expect(screen.getByRole("status").textContent).toContain("No connection");
  onLine.mockReturnValue(true);
  act(() => { window.dispatchEvent(new Event("online")); });
  expect(screen.queryByRole("status")).toBeNull();
});

it("is branded Northstar Proposer, and keeps who is signed in and the Sign out under More", async () => {
  const signOut = vi.fn();
  render(
    <ChakraProvider>
      <MemoryRouter initialEntries={["/dashboard"]}>
        <AccountContext.Provider value={{ email: "ana@acme.test", workspace: "acme", role: "member", signOut }}>
          <PhoneShell><p>page</p></PhoneShell>
        </AccountContext.Provider>
      </MemoryRouter>
    </ChakraProvider>,
  );
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Northstar Proposer");
  expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "More" }));
  expect(await screen.findByText("ana@acme.test")).toBeTruthy();
  expect(screen.getByText("acme · member")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(signOut).toHaveBeenCalled();
});
