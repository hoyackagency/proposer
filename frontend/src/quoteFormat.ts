// Display helpers for quote lines and the item catalog. Money is computed by the API; the browser only prints it.

export type ItemKind = "recurring_service" | "one_time_fee" | "physical_good" | "digital_good" | "usage";
export type Billing = "one_time" | "monthly" | "quarterly" | "semiannual" | "annual" | "usage";

const MONEY = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function formatMoney(n: number): string {
  return MONEY.format(n);
}

// The same words the exported document prints.
const BILLING_LABELS: Record<Billing, string> = {
  one_time: "One-time",
  monthly: "Monthly",
  quarterly: "Quarterly",
  semiannual: "Every 6 months",
  annual: "Annual",
  usage: "On actual usage",
};

export function billingLabel(billing: string): string {
  return BILLING_LABELS[billing as Billing] ?? billing;
}

export const ITEM_KINDS: { value: ItemKind; label: string }[] = [
  { value: "recurring_service", label: "Recurring service" },
  { value: "one_time_fee", label: "One-time fee" },
  { value: "physical_good", label: "Physical good" },
  { value: "digital_good", label: "Digital good or license" },
  { value: "usage", label: "Usage" },
];

export function kindLabel(kind: string): string {
  return ITEM_KINDS.find((entry) => entry.value === kind)?.label ?? kind;
}

const RECURRING: Billing[] = ["monthly", "quarterly", "semiannual", "annual"];

/** The billings a kind of item may use: the backend's check_kind_billing rule. */
export function allowedBillings(kind: string): Billing[] {
  switch (kind) {
    case "recurring_service":
      return [...RECURRING];
    case "one_time_fee":
    case "physical_good":
      return ["one_time"];
    case "digital_good":
      return ["one_time", ...RECURRING];
    case "usage":
      return ["usage"];
    default:
      return [];
  }
}

/** The fields of `after` that differ from `before`, for a PATCH that sends only what changed (null clears a field). */
export function changedFields<T extends Record<string, unknown>>(before: T, after: T): Partial<T> {
  const patch: Partial<T> = {};
  for (const key of Object.keys(after) as (keyof T)[]) {
    if (after[key] !== before[key]) patch[key] = after[key];
  }
  return patch;
}

const FIELD_LABELS: Record<string, string> = {
  scope_ref: "Covers (scope)",
  unit_price: "Unit price",
  unit_cost: "Internal cost",
  term_months: "Term (months)",
  default_term_months: "Default term (months)",
  quantity: "Quantity",
  name: "Name",
  sku: "SKU",
  kind: "Kind",
  billing: "Billing",
  unit: "Unit",
};

/** A failed API call in plain words: FastAPI's {"detail": ...}, including a 422 list of field errors. */
export function plainError(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error ?? "");
  let detail: unknown;
  try {
    detail = (JSON.parse(message) as { detail?: unknown })?.detail;
  } catch {
    return message || "Unknown error";
  }
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((entry: { loc?: unknown[]; msg?: string }) => {
        const text = String(entry?.msg ?? "").replace(/^Value error, /, "");
        const field = (entry?.loc ?? []).filter((part) => part !== "body").pop();
        return typeof field === "string" ? `${FIELD_LABELS[field] ?? field}: ${text}` : text;
      })
      .join("; ");
  }
  return detail === undefined ? message || "Unknown error" : JSON.stringify(detail);
}

/** A number input's text as a number, or null when blank. */
export function numberOrNull(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
