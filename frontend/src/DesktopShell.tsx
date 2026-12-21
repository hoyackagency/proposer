// The frame for tablets and desktops, as northstar-fe's AppShell: a dark sidebar from 1024px, and below that a slim
// top bar whose menu opens the same sidebar as a drawer. Phones get mobile/PhoneShell instead.
import { useEffect, type ReactNode } from "react";
import { Box, Container, Drawer, DrawerCloseButton, DrawerContent, DrawerOverlay, IconButton, Text, useDisclosure } from "@chakra-ui/react";
import { Bot, BookOpen, Building2, FileSignature, FileText, LayoutDashboard, LogOut, type LucideIcon, Megaphone, Menu, Package, Settings } from "lucide-react";
import { NavLink, useLocation } from "react-router-dom";
import { useAccount, workspaceLine } from "./auth/account";
import { NAV_ITEMS } from "./navigation";

const NAV_ICONS: Record<string, LucideIcon> = {
  "/dashboard": LayoutDashboard, "/proposals": FileText, "/clients": Building2, "/campaigns": Megaphone, "/catalog": Package,
  "/contracts": FileSignature, "/agents": Bot, "/settings": Settings, "/profile": BookOpen,
};

const under = (pathname: string, to: string) => pathname === to || pathname.startsWith(`${to}/`);

/** The brand, who is signed in, the sections and Sign out. The sidebar and the drawer both render this. */
function ShellNavigation() {
  const account = useAccount();
  const workspace = account ? workspaceLine(account) : "";
  return (
    <Box className="app-sidebar-inner">
      <Box className="app-sidebar-brand">
        <Text className="app-sidebar-name">Northstar</Text>
        <Text className="app-sidebar-module">Proposer</Text>
        {account && (
          <Box className="app-sidebar-account">
            {account.email && <Text className="app-sidebar-account-line" title={account.email}>{account.email}</Text>}
            {workspace && <Text className="app-sidebar-account-line" title={workspace}>{workspace}</Text>}
          </Box>
        )}
      </Box>
      <Box as="nav" aria-label="Primary" className="app-sidebar-nav">
        {NAV_ITEMS.map((item) => {
          const Icon = NAV_ICONS[item.to] ?? FileText;
          return (
            <NavLink key={item.to} to={item.to} className={({ isActive }) => `app-nav-link ${isActive ? "active" : ""}`}>
              <Icon size={16} aria-hidden />
              {item.label}
            </NavLink>
          );
        })}
      </Box>
      {account && (
        <Box className="app-sidebar-footer">
          <button type="button" className="app-nav-link app-sign-out" onClick={account.signOut}>
            <LogOut size={16} aria-hidden />
            Sign out
          </button>
        </Box>
      )}
    </Box>
  );
}

export function DesktopShell({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  const menu = useDisclosure();
  const { onClose } = menu;
  const current = NAV_ITEMS.find((item) => under(pathname, item.to));

  // A link in the drawer was followed: the page it opened is what the person wants to see.
  useEffect(() => { onClose(); }, [pathname, onClose]);

  return (
    <Box className="app-shell">
      <Box as="aside" className="app-sidebar">
        <ShellNavigation />
      </Box>
      <Box className="app-content">
        <Box as="header" className="app-top-bar">
          <IconButton aria-label="Open menu" icon={<Menu size={20} aria-hidden />} variant="ghost" onClick={menu.onOpen} />
          <Text className="app-top-bar-title">
            Northstar Proposer{current && <Text as="span" className="app-top-bar-section"> / {current.label}</Text>}
          </Text>
        </Box>
        <Box as="main" className="app-main">
          <Container maxW="1240px" px={0}>{children}</Container>
        </Box>
      </Box>
      <Drawer isOpen={menu.isOpen} onClose={menu.onClose} placement="left">
        <DrawerOverlay />
        <DrawerContent maxW="18rem" aria-label="Menu">
          <DrawerCloseButton top={4} color="whiteAlpha.800" _hover={{ bg: "whiteAlpha.200", color: "white" }} />
          <ShellNavigation />
        </DrawerContent>
      </Drawer>
    </Box>
  );
}
