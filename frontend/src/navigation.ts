// The app's sections, in menu order. The desktop menu shows all of them in a row; the phone layout puts the
// `primary` ones on its bottom bar and the rest under "More".
export type NavItem = { to: string; label: string; primary?: boolean };

export const NAV_ITEMS: NavItem[] = [
  { to: "/dashboard", label: "Dashboard", primary: true },
  { to: "/proposals", label: "Proposals", primary: true },
  { to: "/clients", label: "Clients", primary: true },
  { to: "/campaigns", label: "Campaigns" },
  { to: "/catalog", label: "Catalog" },
  { to: "/contracts", label: "Contracts" },
  { to: "/agents", label: "Agents" },
  { to: "/settings", label: "Settings" },
  { to: "/profile", label: "Company Profile" },
];
