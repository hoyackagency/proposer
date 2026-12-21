import { type ReactNode } from "react";
import {
  Box, Button, Drawer, DrawerBody, DrawerCloseButton, DrawerContent, DrawerHeader, DrawerOverlay, Heading, Stack, Text, useDisclosure,
} from "@chakra-ui/react";
import { Building2, FileText, LayoutDashboard, LogOut, Menu, type LucideIcon } from "lucide-react";
import { NavLink, useLocation } from "react-router-dom";
import { useAccount, workspaceLine } from "../auth/account";
import { NAV_ITEMS } from "../navigation";
import { useOnline } from "./useOnline";

const ICONS: Record<string, LucideIcon> = { "/dashboard": LayoutDashboard, "/proposals": FileText, "/clients": Building2 };
const PRIMARY = NAV_ITEMS.filter((item) => item.primary);
const SECONDARY = NAV_ITEMS.filter((item) => !item.primary);

const under = (pathname: string, to: string) => pathname === to || pathname.startsWith(`${to}/`);

/** The phone frame: a slim title bar, the page, and a bottom bar with the main sections and a "More" sheet. The sheet
 *  also says who is signed in and has the Sign out. */
export function PhoneShell({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  const account = useAccount();
  const more = useDisclosure();
  const online = useOnline();
  const current = NAV_ITEMS.find((item) => under(pathname, item.to));
  const inMore = SECONDARY.some((item) => under(pathname, item.to));
  return (
    <Box className="phone-shell">
      <Box as="header" className="phone-top-bar">
        <Heading as="h1" size="sm">Northstar Proposer</Heading>
        {current && <Text color="gray.600" fontSize="sm">{current.label}</Text>}
      </Box>
      {!online && <Box className="phone-offline" role="status">No connection. Nothing can load or be saved until you are back online.</Box>}
      <Box as="main" className="phone-main">{children}</Box>
      <Box as="nav" className="phone-tab-bar" aria-label="Sections">
        {PRIMARY.map((item) => {
          const Icon = ICONS[item.to] ?? FileText;
          return (
            <NavLink key={item.to} to={item.to} className={({ isActive }) => `phone-tab ${isActive ? "active" : ""}`}>
              <Icon size={20} aria-hidden />
              <span>{item.label}</span>
            </NavLink>
          );
        })}
        <button type="button" className={`phone-tab ${inMore ? "active" : ""}`} onClick={more.onOpen} aria-haspopup="dialog">
          <Menu size={20} aria-hidden />
          <span>More</span>
        </button>
      </Box>
      <Drawer isOpen={more.isOpen} onClose={more.onClose} placement="bottom">
        <DrawerOverlay />
        <DrawerContent borderTopRadius="16px" pb="env(safe-area-inset-bottom)">
          <DrawerCloseButton />
          <DrawerHeader pb={1}>More</DrawerHeader>
          <DrawerBody pb={5}>
            <Text color="gray.600" fontSize="sm" mb={3}>These sections are laid out for a larger screen.</Text>
            <Stack spacing={2}>
              {SECONDARY.map((item) => (
                <NavLink key={item.to} to={item.to} onClick={more.onClose} className={({ isActive }) => `phone-more-link ${isActive ? "active" : ""}`}>
                  {item.label}
                </NavLink>
              ))}
            </Stack>
            {account && (
              <Box mt={5} pt={4} borderTopWidth="1px">
                {account.email && <Text fontSize="sm" fontWeight="600" noOfLines={1}>{account.email}</Text>}
                {workspaceLine(account) && <Text fontSize="sm" color="hsl(var(--muted-foreground))">{workspaceLine(account)}</Text>}
                <Button mt={3} width="100%" minH="48px" variant="outline" leftIcon={<LogOut size={16} aria-hidden />} onClick={account.signOut}>
                  Sign out
                </Button>
              </Box>
            )}
          </DrawerBody>
        </DrawerContent>
      </Drawer>
    </Box>
  );
}
