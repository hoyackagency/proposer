// Sign-in is Supabase's (NRST-26). A build without VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY has no sign-in:
// the app renders as it always did and sends no credentials, which is right for an API that asks for none.
import { createClient, type SupabaseClient } from "@supabase/supabase-js";

const url: string | undefined = import.meta.env.VITE_SUPABASE_URL;
const anonKey: string | undefined = import.meta.env.VITE_SUPABASE_ANON_KEY;

export const supabaseConfigured = Boolean(url && anonKey);

let client: SupabaseClient | null = null;

export function getSupabase(): SupabaseClient {
  if (!url || !anonKey) throw new Error("VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY are not set.");
  client ??= createClient(url, anonKey);
  return client;
}

// What an emailed link left after the # of the address this visit began on. Read before the client is made: the
// client takes it off the address. An invitation or a password-reset link signs the person in, and they choose a
// password before anything else.
const arrival = new URLSearchParams(typeof window === "undefined" ? "" : window.location.hash.slice(1));
export const arrivedToChoosePassword = ["invite", "recovery"].includes(arrival.get("type") ?? "") && arrival.has("access_token");
export const arrivedOnSpentLink = arrival.has("error_code") || arrival.has("error");

const ORGANIZATION_KEY = "proposer.organizationId";

/** The workspace chosen on this browser, sent as X-Organization-Id. Null: the API uses the person's only one, or asks. */
export function storedOrganizationId(): string | null {
  try { return localStorage.getItem(ORGANIZATION_KEY); } catch { return null; }
}

export function storeOrganizationId(organizationId: string | null): void {
  try {
    if (organizationId) localStorage.setItem(ORGANIZATION_KEY, organizationId);
    else localStorage.removeItem(ORGANIZATION_KEY);
  } catch { /* storage is off: the API falls back to the person's only workspace, or asks */ }
}

/** What every API request carries: the signed-in person's access token (Supabase refreshes it when due) and the
 *  chosen workspace. Empty when sign-in is not configured or nobody is signed in. */
export async function authHeaders(): Promise<Record<string, string>> {
  if (!supabaseConfigured) return {};
  const { data } = await getSupabase().auth.getSession();
  const token = data.session?.access_token;
  if (!token) return {};
  const organizationId = storedOrganizationId();
  return { Authorization: `Bearer ${token}`, ...(organizationId ? { "X-Organization-Id": organizationId } : {}) };
}

/** Told when the API answers 401 to a request that carried a sign-in: the gate checks the session again. */
export const UNAUTHORIZED_EVENT = "proposer:unauthorized";
