// How a stored value reads on screen. Badges are sentence-case pills (theme.ts), so a raw value from the API, such as
// "t_and_m", "gate_failed" or "not_calibrated", is turned into words before a badge shows it.

/** The pricing methods by name; the dashboard's pricing mix and the proposal header use the same words. */
export const PRICING_METHOD_LABELS: Record<string, string> = {
  auto: "Automatic", t_and_m: "Time and materials", fixed_price: "Fixed price", value_pricing: "Value pricing",
  subscription: "Subscription", license: "License",
};

/** The bidding methodologies by name; the planning settings and an engine run's Methodology badge use the same words. */
const BIDDING_METHODOLOGY_LABELS: Record<string, string> = {
  sfp: "Simple Function Points (SFP)", story_points: "Story points", bottom_up: "Bottom-up", mixed: "Mixed",
};

/** Where a proposal's discovery came from. */
const INPUT_MODE_LABELS: Record<string, string> = {
  interactive: "Interactive", imported: "Imported", "sales-funnel-hub": "Sales Funnel Hub",
};

/** A stored value in sentence case: "gate_failed" reads "Gate failed", "draft" reads "Draft". Empty for no value. */
export function valueLabel(value: string | null | undefined): string {
  if (!value) return "";
  const words = value.replace(/_/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function pricingMethodLabel(value: string | null | undefined): string {
  return PRICING_METHOD_LABELS[value ?? "auto"] ?? valueLabel(value);
}

export function biddingMethodologyLabel(value: string | null | undefined): string {
  return (value && BIDDING_METHODOLOGY_LABELS[value]) || valueLabel(value);
}

export function inputModeLabel(value: string | null | undefined): string {
  return (value && INPUT_MODE_LABELS[value]) || valueLabel(value);
}
