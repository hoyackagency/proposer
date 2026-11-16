import { describe, expect, it } from "vitest";
import { allowedBillings, billingLabel, changedFields, formatMoney, plainError } from "./quoteFormat";

describe("formatMoney", () => {
  it("prints dollars with thousands separators and cents", () => {
    expect(formatMoney(1499.97)).toBe("$1,499.97");
    expect(formatMoney(0)).toBe("$0.00");
    expect(formatMoney(12)).toBe("$12.00");
  });
});

describe("allowedBillings", () => {
  it("bills physical goods once", () => {
    expect(allowedBillings("physical_good")).toEqual(["one_time"]);
  });

  it("bills recurring services on the four recurring periods", () => {
    expect(allowedBillings("recurring_service")).toEqual(["monthly", "quarterly", "semiannual", "annual"]);
  });

  it("follows the backend's kind and billing rule for the other kinds", () => {
    expect(allowedBillings("one_time_fee")).toEqual(["one_time"]);
    expect(allowedBillings("digital_good")).toEqual(["one_time", "monthly", "quarterly", "semiannual", "annual"]);
    expect(allowedBillings("usage")).toEqual(["usage"]);
  });
});

describe("billingLabel", () => {
  it("uses the exported document's words", () => {
    expect(billingLabel("semiannual")).toBe("Every 6 months");
    expect(billingLabel("one_time")).toBe("One-time");
    expect(billingLabel("monthly")).toBe("Monthly");
    expect(billingLabel("quarterly")).toBe("Quarterly");
    expect(billingLabel("annual")).toBe("Annual");
    expect(billingLabel("usage")).toBe("On actual usage");
  });
});

describe("changedFields", () => {
  it("keeps only the fields that changed", () => {
    expect(changedFields({ a: 1, b: "x", c: true }, { a: 1, b: "y", c: true })).toEqual({ b: "y" });
  });

  it("sends an explicit null when a nullable field is cleared", () => {
    expect(changedFields({ unit_cost: 10, clin: "0001" }, { unit_cost: null, clin: "0001" })).toEqual({ unit_cost: null });
  });

  it("returns nothing when nothing changed", () => {
    expect(changedFields({ term_months: null }, { term_months: null })).toEqual({});
  });
});

describe("plainError", () => {
  const http = (detail: unknown) => new Error(JSON.stringify({ detail }));

  it("names the field in plain words for a validation error", () => {
    expect(plainError(http([{ loc: ["body", "scope_ref"], msg: "String should have at least 1 character", type: "string_too_short" }])))
      .toBe("Covers (scope): String should have at least 1 character");
  });

  it("drops pydantic's prefix on a whole-form error", () => {
    expect(plainError(http([{ loc: ["body"], msg: "Value error, without item_id a line needs: name, kind", type: "value_error" }])))
      .toBe("without item_id a line needs: name, kind");
  });

  it("passes a plain detail through", () => {
    expect(plainError(http("physical_good cannot be billed monthly; allowed: one_time"))).toBe("physical_good cannot be billed monthly; allowed: one_time");
  });

  it("falls back to the message of a non-JSON error", () => {
    expect(plainError(new Error("Network down"))).toBe("Network down");
  });
});
