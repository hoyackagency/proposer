import { expect, it } from "vitest";
import { LlmStatus } from "./api/client";
import { llmStatusView, quarantineSummary } from "./llmStatusChip";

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

it("shows a healthy status green, with the text the workspace smoke test reads", () => {
  const view = llmStatusView(status([]));
  expect(view.bad).toBe(false);
  expect(view.text).toBe("Gateway ok · manifest 1 min · cap 1 MiB (manifest) · roles 0/0");
  expect(view.tip).toBe("Reviewers attested 16/16");
});

it("turns red and appends the count when a seat is quarantined, and lists the seats first in the tooltip", () => {
  const view = llmStatusView(status([{ profile: "adversary-ceo-sol", slots: 1, since: "2026-11-11T01:36:01+00:00" }]));
  expect(view.bad).toBe(true);
  expect(view.text).toBe("Gateway ok · manifest 1 min · cap 1 MiB (manifest) · roles 0/0 · 1 reviewer seat quarantined");
  expect(view.tip.split("\n")).toEqual([
    "Quarantined reviewer seats run no review until an operator clears them (scripts/recover_adversarial_profile.py):",
    "✗ adversary-ceo-sol since 2026-11-11 01:36Z",
    "Reviewers attested 16/16",
  ]);
});

it("is still red for the reasons it was before: gateway down, stale manifest, an unattested role", () => {
  const healthy = status([]);
  expect(llmStatusView({ ...healthy, gateway: { ok: false, health_status: 503 } }).bad).toBe(true);
  expect(llmStatusView({ ...healthy, manifest: { ...healthy.manifest, fresh: false } }).bad).toBe(true);
  const unattested = llmStatusView({ ...healthy, roles: [{ role: "writer", profile: "proposal-writer", attested: false, model: null, verified_at: null }] });
  expect(unattested.bad).toBe(true);
  expect(unattested.tip).toContain("✗ writer: proposal-writer (not attested)");
});
