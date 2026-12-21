import { expect, it } from "vitest";
import { biddingMethodologyLabel, inputModeLabel, pricingMethodLabel, valueLabel } from "./labels";

it("turns a raw value into sentence-case words for a badge", () => {
  expect(valueLabel("draft")).toBe("Draft");
  expect(valueLabel("gate_failed")).toBe("Gate failed");
  expect(valueLabel("not_calibrated")).toBe("Not calibrated");
  expect(valueLabel(null)).toBe("");
  expect(valueLabel(undefined)).toBe("");
});

it("names the pricing methods and input modes, and falls back to the words of the value", () => {
  expect(pricingMethodLabel("t_and_m")).toBe("Time and materials");
  expect(pricingMethodLabel("fixed_price")).toBe("Fixed price");
  expect(pricingMethodLabel(null)).toBe("Automatic");
  expect(pricingMethodLabel("per_seat")).toBe("Per seat");
  expect(inputModeLabel("sales-funnel-hub")).toBe("Sales Funnel Hub");
  expect(inputModeLabel("interactive")).toBe("Interactive");
  expect(inputModeLabel("from_notes")).toBe("From notes");
});

it("names the bidding methodologies, and falls back to the words of the value", () => {
  expect(biddingMethodologyLabel("story_points")).toBe("Story points");
  expect(biddingMethodologyLabel("sfp")).toBe("Simple Function Points (SFP)");
  expect(biddingMethodologyLabel("bottom_up")).toBe("Bottom-up");
  expect(biddingMethodologyLabel("mixed")).toBe("Mixed");
  expect(biddingMethodologyLabel("use_case_points")).toBe("Use case points");
  expect(biddingMethodologyLabel(null)).toBe("");
});
