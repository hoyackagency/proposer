import { LlmStatus } from "./api/client";

/** The quarantined reviewer seats in a status, as chip text and tooltip lines; null when there are none. */
export function quarantineSummary(status: LlmStatus): { text: string; tip: string[] } | null {
  const seats = status.profiles.reviewers.quarantined ?? [];
  if (!seats.length) return null;
  const when = (since: string | null) => (since ? `${since.slice(0, 10)} ${since.slice(11, 16)}Z` : "unknown");
  return {
    text: `${seats.length} reviewer ${seats.length === 1 ? "seat" : "seats"} quarantined`,
    tip: [
      "Quarantined reviewer seats run no review until an operator clears them (scripts/recover_adversarial_profile.py):",
      ...seats.map((seat) => `✗ ${seat.profile} since ${when(seat.since)}`),
    ],
  };
}
