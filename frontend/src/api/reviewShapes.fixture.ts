// Type-level fixture: payloads shaped like the real backend responses. `tsc --noEmit` fails when the
// client types drift from them (for example members as a count, or a nullable cluster_key).
import type { AutomaticReview, ReviewPanel } from "./client";

export const automaticFixture: AutomaticReview = {
  automatic_enabled: true,
  writer_run_id: "run-1",
  status: "completed",
  terminal: true,
  panel_id: "panel-1",
  verdict: "CONCERNS",
  score: 82,
  selected_run_id: "run-2",
  finalized_run_id: "run-3",
  decisions: { applied: 1, declined_outside_offer: 0, owner_needed: 2, not_sent: 0 },
  owner_needed: [
    { cluster_key: "c-1", severity: "high", section: "pricing", summary: "Price basis unclear", rationale: "Needs evidence", reviewers: 3, members: ["k1", "k2"], answer: null, answer_status: "unanswered" },
    { cluster_key: null, severity: "medium", section: "", summary: "Older item", rationale: "", reviewers: null, members: [], answer: null, answer_status: "unanswered" },
  ],
  answers: { answered: 0, pending: 0, owner_needed: 2, can_apply: false, last_pass: { id: "pass-1", status: "completed", run_id: "run-3", counts: { applied: 1 }, error: null } },
  report_path: "/proposals/p/adversarial-reviews/panel-1/report",
  error: null,
};

export const panelFixture: ReviewPanel = {
  id: "panel-1",
  base_run_id: "run-1",
  status: "completed",
  verdict: "CONCERNS",
  selected_round_id: "round-1",
  selected_run_id: "run-2",
  error: null,
  cancel_requested: false,
  tokens_used: 1000,
  reserved_tokens: 0,
  rounds: [{
    id: "round-1", number: 1, score: 82, verdict: "CONCERNS", revision_id: "rev-1", packet_hash: "abc", jobs: [],
    findings: [
      { id: "f1", stable_key: "k1", cluster_key: "c-1", severity: "high", category: "unsupported_claim", location: "proposal:line 3", claim: "Claim A", source_location: null, source_quote: null, explanation: "E", client_impact: "I", required_fix: "F", verification_step: "V", provenance: ["cfo"], answer: null },
      { id: "f2", stable_key: "k2", cluster_key: "c-1", severity: "high", category: "unsupported_claim", location: "proposal:line 3", claim: "Claim B", source_location: null, source_quote: null, explanation: "E", client_impact: "I", required_fix: "F", verification_step: "V", provenance: ["ceo"], answer: null },
    ],
    report: {
      cluster_count: 1,
      material_clusters: 1,
      clusters: [{ cluster_key: "c-1", section: "pricing", editable: true, field: "pricing", severity: "high", dimension: null, reviewers: 2, members: ["k1", "k2"], representative: "k1", quote: "The price is fixed.", explanation: "E", fixes: ["F"], owner_evidence_required: true, material: true, categories: ["unsupported_claim"], quoted_in: ["pricing"] }],
    },
  }],
  revision: {
    status: "applied", run_id: "run-2", summary: null, tokens_used: 10, error: null, edits_applied: [], edits_dropped: [],
    decisions: [{ cluster_key: "c-1", members: ["k1", "k2"], section: "pricing", severity: "high", summary: "S", decision: "owner_needed", rationale: "R", offer_basis: null, source: "writer" }],
    decisions_by_finding: { k1: { stable_key: "k1", decision: "owner_needed" } },
  },
};
