// Who is signed in, and for which workspace (NRST-26). Wraps the whole app: nothing behind it renders, and no API
// call is made, until Supabase has a session and GET /session says who that is to Proposer.
import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Alert, AlertIcon, Box, Button, Container, FormControl, FormLabel, Heading, HStack, Input, Spinner, Stack, Text } from "@chakra-ui/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { Session } from "@supabase/supabase-js";
import { api, HttpError, type SessionInfo } from "../api/client";
import { AccountContext, type Account } from "./account";
import { arrivedOnSpentLink, arrivedToChoosePassword, getSupabase, storeOrganizationId, supabaseConfigured, UNAUTHORIZED_EVENT } from "./supabase";

const MIN_PASSWORD_LENGTH = 12; // the Supabase project has a minimum of its own, which is the one enforced

type Choice = { organization_id: string; name: string; role: string };

/** What a refusal's JSON body says, if it is one. */
function refusal(error: unknown): { code?: string; organizations?: Choice[] } {
  if (!(error instanceof HttpError)) return {};
  try { return JSON.parse(error.message) ?? {}; } catch { return {}; }
}

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Container maxW="420px" py={16}>
      <Stack spacing={5}>
        <Box>
          <Heading size="lg">Northstar Proposer</Heading>
          <Text color="gray.600">{title}</Text>
        </Box>
        {children}
      </Stack>
    </Container>
  );
}

function SignIn({ notice }: { notice: string }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ status: "error" | "info"; text: string } | null>(notice ? { status: "info", text: notice } : null);

  const signIn = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    const { error } = await getSupabase().auth.signInWithPassword({ email: email.trim(), password });
    setBusy(false);
    if (error) setMessage({ status: "error", text: error.message });
  };
  const sendReset = async () => {
    if (!email.trim()) { setMessage({ status: "error", text: "Enter your email address first." }); return; }
    setBusy(true);
    const { error } = await getSupabase().auth.resetPasswordForEmail(email.trim(), { redirectTo: window.location.origin });
    setBusy(false);
    setMessage(error ? { status: "error", text: error.message } : { status: "info", text: "If that address has an account, a link to choose a new password is on its way." });
  };

  return (
    <Card title="Sign in">
      <form onSubmit={signIn}>
        <Stack spacing={4}>
          {message && <Alert status={message.status}><AlertIcon />{message.text}</Alert>}
          <FormControl isRequired><FormLabel>Email</FormLabel><Input type="email" autoComplete="username" value={email} onChange={(event) => setEmail(event.target.value)} /></FormControl>
          <FormControl isRequired><FormLabel>Password</FormLabel><Input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} /></FormControl>
          <Button type="submit" colorScheme="blue" isLoading={busy}>Sign in</Button>
          <Button variant="link" size="sm" onClick={sendReset} isDisabled={busy}>Forgot your password?</Button>
        </Stack>
      </form>
    </Card>
  );
}

function ChoosePassword({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (password.length < MIN_PASSWORD_LENGTH) { setError(`Use at least ${MIN_PASSWORD_LENGTH} characters.`); return; }
    setBusy(true);
    const { error: failure } = await getSupabase().auth.updateUser({ password });
    setBusy(false);
    if (failure) setError(failure.message); else onDone();
  };
  return (
    <Card title="Choose a password">
      <form onSubmit={save}>
        <Stack spacing={4}>
          {error && <Alert status="error"><AlertIcon />{error}</Alert>}
          <FormControl isRequired><FormLabel>New password</FormLabel><Input type="password" autoComplete="new-password" value={password} onChange={(event) => setPassword(event.target.value)} /></FormControl>
          <Button type="submit" colorScheme="blue" isLoading={busy}>Save password</Button>
        </Stack>
      </form>
    </Card>
  );
}

function SignedIn({ session, children }: { session: Session; children: ReactNode }) {
  const queryClient = useQueryClient();
  const who = useQuery<SessionInfo>({ queryKey: ["session", session.user.id], queryFn: api.session, retry: false });
  const signOut = () => { void getSupabase().auth.signOut(); };
  // Another workspace, or none: everything fetched so far was for the old one, so it is dropped and asked for again.
  const choose = (organizationId: string | null) => { storeOrganizationId(organizationId); void queryClient.resetQueries(); };

  useEffect(() => {
    const recheck = () => { void who.refetch(); };
    window.addEventListener(UNAUTHORIZED_EVENT, recheck);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, recheck);
  }, [who]);

  const status = who.error instanceof HttpError ? who.error.status : 0;
  const refused = refusal(who.error);
  useEffect(() => {
    if (status === 401) void getSupabase().auth.signOut(); // the API does not take this sign-in: start again
    // The workspace remembered on this browser is one this person is not in: forget it and ask again.
    if (refused.code === "not_a_member") choose(null);
  }, [status, refused.code]); // eslint-disable-line react-hooks/exhaustive-deps

  if (who.isPending || status === 401 || refused.code === "not_a_member") return <Card title="Signing in"><Spinner /></Card>;
  if (refused.code === "organization_required") {
    return (
      <Card title="Choose a workspace">
        <Stack>
          {(refused.organizations ?? []).map((each) => (
            <Button key={each.organization_id} justifyContent="space-between" onClick={() => choose(each.organization_id)}>
              <span>{each.name}</span><Text as="span" fontSize="sm" color="gray.600">{each.role}</Text>
            </Button>
          ))}
          <Button variant="link" size="sm" onClick={signOut}>Sign out</Button>
        </Stack>
      </Card>
    );
  }
  if (who.error) {
    const text = refused.code === "no_organization" ? `${session.user.email ?? "This account"} does not belong to a workspace yet. Ask an owner to invite this address.`
      : refused.code === "inactive_person" ? "This account has been deactivated."
      : `Proposer could not check who you are: ${who.error.message}`;
    return (
      <Card title="Signed in">
        <Alert status="warning"><AlertIcon />{text}</Alert>
        <HStack><Button onClick={() => who.refetch()}>Try again</Button><Button variant="link" onClick={signOut}>Sign out</Button></HStack>
      </Card>
    );
  }
  // The app's frame shows who this is and the Sign out (the desktop sidebar, the phone's "More" sheet).
  const account: Account = {
    email: who.data?.person?.email ?? session.user.email ?? null,
    workspace: who.data?.organization?.slug ?? null,
    role: who.data?.organization ? who.data.role ?? null : null,
    signOut,
  };
  return <AccountContext.Provider value={account}>{children}</AccountContext.Provider>;
}

export function AuthGate({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  // undefined until Supabase has said whether someone is signed in.
  const [session, setSession] = useState<Session | null | undefined>(supabaseConfigured ? undefined : null);
  const [choosingPassword, setChoosingPassword] = useState(arrivedToChoosePassword);

  useEffect(() => {
    if (!supabaseConfigured) return;
    let live = true;
    const supabase = getSupabase();
    void supabase.auth.getSession().then(({ data }) => { if (live) setSession(data.session); });
    const { data } = supabase.auth.onAuthStateChange((event, next) => {
      setSession(next);
      if (event === "PASSWORD_RECOVERY") setChoosingPassword(true);
      if (event === "SIGNED_OUT") { setChoosingPassword(false); queryClient.clear(); }
    });
    return () => { live = false; data.subscription.unsubscribe(); };
  }, [queryClient]);

  if (!supabaseConfigured) return <>{children}</>;
  if (session === undefined) return <Card title="Loading"><Spinner /></Card>;
  if (session === null) return <SignIn notice={arrivedOnSpentLink ? "That link has expired or was already used. Sign in, or ask for a new one." : ""} />;
  if (choosingPassword) return <ChoosePassword onDone={() => setChoosingPassword(false)} />;
  return <SignedIn session={session}>{children}</SignedIn>;
}
