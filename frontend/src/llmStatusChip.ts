import { LlmStatus } from "./api/client";

function formatCap(chars: number | null): string {
  if (chars == null) return "unknown";
  return chars >= 1048576 && chars % 1048576 === 0 ? `${chars / 1048576} MiB` : chars >= 1024 && chars % 1024 === 0 ? `${chars / 1024} KiB` : `${chars} chars`;
}

function formatAge(seconds: number | null): string {
  if (seconds == null) return "absent";
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)} h`;
  return `${Math.round(seconds / 86400)} d`;
}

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

/** What the gateway status chip shows: red (bad) when the gateway is down, the manifest is stale, a role is not
 *  attested or a reviewer seat is quarantined; its one-line text; and its tooltip. */
export function llmStatusView(status: LlmStatus): { bad: boolean; text: string; tip: string } {
  const roles = status.roles ?? [];
  const unattested = roles.filter((r) => !r.attested);
  const quarantine = quarantineSummary(status);
  const bad = !status.gateway.ok || !status.manifest.fresh || unattested.length > 0 || quarantine !== null;
  const text = `Gateway ${status.gateway.ok ? "ok" : "down"} · manifest ${formatAge(status.manifest.age_seconds)} · cap ${formatCap(status.message_cap.chars)} (${status.message_cap.source ?? "unknown"}) · roles ${roles.length - unattested.length}/${roles.length}${quarantine ? ` · ${quarantine.text}` : ""}`;
  const missing = status.profiles.reviewers.missing;
  const reviewerTip = missing.length
    ? `Reviewers attested ${status.profiles.reviewers.attested}/${status.profiles.reviewers.expected}. Missing: ${missing.join(", ")}`
    : `Reviewers attested ${status.profiles.reviewers.attested}/${status.profiles.reviewers.expected}`;
  const roleTip = roles.map((r) => `${r.attested ? "✓" : "✗"} ${r.role}: ${r.profile ?? "unknown"}${r.attested ? "" : " (not attested)"}`);
  return { bad, text, tip: [...(quarantine?.tip ?? []), reviewerTip, ...roleTip].join("\n") };
}
