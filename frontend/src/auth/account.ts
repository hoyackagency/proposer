// Who is signed in, for the app's frame to show. AuthGate provides it once /session has answered; the desktop
// sidebar and the phone's "More" sheet show it with a Sign out, as northstar-fe's shell does.
import { createContext, useContext } from "react";

export type Account = {
  email: string | null;
  /** The workspace's slug, and this person's role in it. */
  workspace: string | null;
  role: string | null;
  signOut: () => void;
};

export const AccountContext = createContext<Account | null>(null);

/** The signed-in account, or null in a build without sign-in. */
export function useAccount(): Account | null {
  return useContext(AccountContext);
}

/** "acme · member": the workspace and the role in it, or "" when /session named neither. */
export function workspaceLine(account: Account): string {
  return [account.workspace, account.role].filter(Boolean).join(" · ");
}
