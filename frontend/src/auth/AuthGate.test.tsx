// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Supabase, as far as the gate and the API client use it. `current` is who is signed in.
let current: { access_token: string; user: { id: string; email: string } } | null = null;
const supabase = {
  auth: {
    getSession: vi.fn(async () => ({ data: { session: current } })),
    onAuthStateChange: vi.fn(() => ({ data: { subscription: { unsubscribe: () => {} } } })),
    signInWithPassword: vi.fn(async () => ({ error: null })),
    signOut: vi.fn(async () => ({ error: null })),
  },
};
vi.mock("@supabase/supabase-js", () => ({ createClient: () => supabase }));

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/** The gate around a marker, from modules loaded afresh so they read the environment as it is now. The marker shows
 *  what the gate hands the app's frame about who is signed in, and its Sign out. */
async function mount() {
  vi.resetModules();
  const { AuthGate } = await import("./AuthGate");
  const { useAccount, workspaceLine } = await import("./account");
  function App() {
    const account = useAccount();
    return (
      <>
        <p>the app</p>
        {account && <p>{account.email} · {workspaceLine(account)}</p>}
        {account && <button type="button" onClick={account.signOut}>Sign out</button>}
      </>
    );
  }
  render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AuthGate><App /></AuthGate>
      </QueryClientProvider>
    </ChakraProvider>,
  );
}

const configure = () => {
  vi.stubEnv("VITE_SUPABASE_URL", "https://project.supabase.test");
  vi.stubEnv("VITE_SUPABASE_ANON_KEY", "anon");
};

beforeEach(() => { current = null; localStorage.clear(); });
afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

it("a build without the Supabase settings has no gate and sends no credentials", async () => {
  vi.stubEnv("VITE_SUPABASE_URL", "");
  vi.stubEnv("VITE_SUPABASE_ANON_KEY", "");
  await mount();
  expect(screen.getByText("the app")).toBeTruthy();
  const { authHeaders } = await import("./supabase");
  expect(await authHeaders()).toEqual({});
});

it("nobody signed in: the sign-in form, and nothing of the app", async () => {
  configure();
  const fetched = vi.fn();
  vi.stubGlobal("fetch", fetched);
  await mount();
  await screen.findByLabelText(/Email/);
  expect(screen.getByRole("heading", { name: "Northstar Proposer" })).toBeTruthy();
  expect(screen.queryByText("the app")).toBeNull();
  await userEvent.type(screen.getByLabelText(/Email/), "ana@acme.test");
  await userEvent.type(screen.getByLabelText(/Password/), "correct horse battery");
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
  expect(supabase.auth.signInWithPassword).toHaveBeenCalledWith({ email: "ana@acme.test", password: "correct horse battery" });
  expect(fetched).not.toHaveBeenCalled();
});

it("signed in: /session is asked with the token and the chosen workspace, then the app shows", async () => {
  configure();
  current = { access_token: "token-1", user: { id: "u1", email: "ana@acme.test" } };
  localStorage.setItem("proposer.organizationId", "org-1");
  const fetched = vi.fn(async () => json(200, { auth: "on", via: "user", role: "member", organization: { id: "org-1", slug: "acme" }, person: { id: "u1", email: "ana@acme.test", display_name: "Ana" } }));
  vi.stubGlobal("fetch", fetched);
  await mount();
  await screen.findByText("the app");
  expect(screen.getByText(/ana@acme\.test · acme · member/)).toBeTruthy();
  const [address, init] = fetched.mock.calls[0] as unknown as [string, RequestInit];
  expect(address).toBe("/api/v1/session");
  expect(init.headers).toMatchObject({ Authorization: "Bearer token-1", "X-Organization-Id": "org-1" });
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(supabase.auth.signOut).toHaveBeenCalled();
});

it("a member of several workspaces chooses one, and it is sent from then on", async () => {
  configure();
  current = { access_token: "token-1", user: { id: "u1", email: "ana@acme.test" } };
  const fetched = vi.fn(async (_address: string, init?: RequestInit) => {
    const chosen = (init?.headers as Record<string, string>)["X-Organization-Id"];
    return chosen
      ? json(200, { auth: "on", via: "user", role: "viewer", organization: { id: chosen, slug: "globex" }, person: null })
      : json(409, { detail: "Choose an organization", code: "organization_required", organizations: [
          { organization_id: "org-1", name: "Acme", role: "member" }, { organization_id: "org-2", name: "Globex", role: "viewer" }] });
  });
  vi.stubGlobal("fetch", fetched);
  await mount();
  await userEvent.click(await screen.findByRole("button", { name: /Globex/ }));
  await screen.findByText("the app");
  expect(localStorage.getItem("proposer.organizationId")).toBe("org-2");
});

it("signed in but in no workspace: told so, and the app stays shut", async () => {
  configure();
  current = { access_token: "token-1", user: { id: "u1", email: "new@nowhere.test" } };
  vi.stubGlobal("fetch", vi.fn(async () => json(403, { detail: "No organization", code: "no_organization" })));
  await mount();
  await screen.findByText(/does not belong to a workspace yet/);
  expect(screen.queryByText("the app")).toBeNull();
});

it("a sign-in the API refuses is signed out", async () => {
  configure();
  current = { access_token: "stale", user: { id: "u1", email: "ana@acme.test" } };
  vi.stubGlobal("fetch", vi.fn(async () => json(401, { detail: "Invalid token", code: "invalid_token" })));
  await mount();
  await waitFor(() => expect(supabase.auth.signOut).toHaveBeenCalled());
});
