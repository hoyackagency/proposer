// The Northstar look for Chakra: the same colors, fonts and corner radius as the unified front end's design tokens
// (northstar-fe, packages/ui/src/tokens.css, light values). The token values themselves are CSS variables in
// styles.css; this file maps Chakra's own names onto them, so components written with Chakra props follow along.
import { extendTheme } from "@chakra-ui/react";

// Hue 230 around the primary (hsl(230 76% 55%) at 500). It replaces Chakra's `blue`, which every primary button,
// link, switch and checkbox in this app asks for. Solid buttons darken one step on hover (500 to 600) and another
// when pressed (700), so 500, 600 and 700 are even steps apart: white text on them is 6.1, 7.3 and 8.7 to 1.
const indigo = {
  50: "#eef1fd", 100: "#d7ddf9", 200: "#b9c4f6", 300: "#93a3f0", 400: "#647aea",
  500: "#3552e3", 600: "#2e47cc", 700: "#2a3fae", 800: "#202f84", 900: "#18235f",
};

export const theme = extendTheme({
  fonts: {
    heading: "'Space Grotesk Variable', 'Space Grotesk', sans-serif",
    body: "'Inter Variable', 'Inter', sans-serif",
  },
  colors: { blue: indigo, brand: indigo },
  // Chakra draws every focus ring with `shadows.outline` (a pale blue of its own, whatever `blue` is). This is
  // northstar-fe's ring instead: 2px of --ring, set off from the control by 2px of the page background.
  shadows: { outline: "0 0 0 2px hsl(var(--background)), 0 0 0 4px hsl(var(--ring))" },
  styles: {
    global: {
      body: { bg: "hsl(var(--background))", color: "hsl(var(--foreground))" },
      "*, *::before, *::after": { borderColor: "hsl(var(--border))" },
      "::selection": { background: "hsl(var(--primary) / .18)" },
    },
  },
  components: {
    Heading: { baseStyle: { fontWeight: 600, letterSpacing: "-0.02em" } },
    Button: { baseStyle: { fontWeight: 600, borderRadius: "md" } },
    // A status pill, as northstar-fe's Badge draws it: sentence case, fully rounded, a hairline border. Sentence case
    // is the text's own: a raw value goes through valueLabel (labels.ts) before a badge shows it.
    Badge: {
      baseStyle: { borderRadius: "full", textTransform: "none", fontWeight: 600, px: 2.5, py: 0.5, fontSize: "xs", letterSpacing: 0 },
      variants: {
        subtle: ({ colorScheme }: { colorScheme: string }) => ({
          bg: `${colorScheme}.50`, color: `${colorScheme}.800`, borderWidth: "1px", borderColor: `${colorScheme}.200`,
        }),
      },
    },
    Table: {
      baseStyle: {
        th: { fontFamily: "body", textTransform: "none", letterSpacing: 0, fontWeight: 500 },
      },
      // The colors go on the variant: Chakra's `simple` variant (the default) sets the header color and the row
      // rules itself, and a variant's styles win over baseStyle.
      variants: {
        simple: {
          th: { color: "hsl(var(--muted-foreground))", borderColor: "hsl(var(--border))" },
          td: { borderColor: "hsl(var(--border))" },
        },
      },
    },
  },
});
