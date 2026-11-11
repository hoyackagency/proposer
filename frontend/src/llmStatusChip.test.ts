import { expect, it } from "vitest";
import { LlmStatus } from "./api/client";
import { quarantineSummary } from "./llmStatusChip";

const status = (quarantined?: { profile: string; slots: number; since: string | null }[]): LlmStatus => ({
  gateway: { ok: true, health_status: 200 },
  manifest: { present: true, age_seconds: 60, fresh: true, verified_at: "2026-11-11T21:57:20+00:00" },
  message_cap: { chars: 1048576, source: "manifest" },
  profiles: {
    writer: { name: "proposal-writer", attested: true, model: "m", reasoning_effort: "high" },
    art_director: { name: "art-director", attested: true, model: "m", reasoning_effort: "medium" },
    reviewers: { attested: 16, expected: 16, missing: [], ...(quarantined ? { quarantined } : {}) },
  },
  roles: [],
  checked_at: "2026-11-11T22:00:00+00:00",
});

it("says nothing when no seat is quarantined, or when the backend does not report quarantine", () => {
  expect(quarantineSummary(status([]))).toBeNull();
  expect(quarantineSummary(status())).toBeNull();
});

it("counts the quarantined seats and lists each with when its last call ended", () => {
  const summary = quarantineSummary(status([
    { profile: "adversary-ceo-sol", slots: 2, since: "2026-11-11T01:36:01+00:00" },
    { profile: "adversary-cto-grok", slots: 1, since: null },
  ]));
  expect(summary?.text).toBe("2 reviewer seats quarantined");
  expect(summary?.tip).toEqual([
    "Quarantined reviewer seats run no review until an operator clears them (scripts/recover_adversarial_profile.py):",
    "✗ adversary-ceo-sol since 2026-11-11 01:36Z",
    "✗ adversary-cto-grok since unknown",
  ]);
});

it("uses the singular for one seat", () => {
  expect(quarantineSummary(status([{ profile: "adversary-cfo-sol", slots: 1, since: null }]))?.text).toBe("1 reviewer seat quarantined");
});
