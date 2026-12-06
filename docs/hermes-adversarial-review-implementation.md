# Adversarial proposal review implementation

Date: 2026-10-11; four-role/four-model expansion and one-pass flow 2026-10-12. Built on the feature branch `feat/hermes-adversarial-review`
(base `3737bdb`, the deployed Gov proposal feature), merged to `main` and deployed on 2026-10-12. Last updated 2026-11-11.

**Note, 2026-12-05.** The Thunderstaff subscription variant is retired. What this document says about it describes removed behaviour; stored Thunderstaff drafts still load, export and revise.

**Current behavior (owner decision of 2026-10-12, [spec §12](hermes-adversarial-review-swarm-spec.md#12-owner-decisions)):** every fresh draft gets one adversarial review; the writer then makes one master revision within what Hoyack offers, and that revision settles as the finalized draft. Nothing is re-reviewed. Sections marked *history* record the earlier multi-round implementation and its validation; they no longer describe how the application behaves.

**Later changes (as of 2026-11-11).** The body below was written in October 2026 and has been corrected in place for these, each marked with its date where it matters:

- Owner answers can be applied by one bounded writer pass (WS11, 2026-10-20; see "Owner answers").
- The revision and the commitment audit run on their own specialist profiles (WS18, 2026-10-20).
- Alembic owns the review tables on Postgres (WS15, 2026-10-21).
- The time budgets are longer (Phase A, 2026-10-24): `revision_timeout_seconds` defaults to 1800 and `max_duration_seconds` to 5400.
- Several panels can run at once (`PIPELINE_CONCURRENCY`, 2026-11-08), and reviewer seats can be moved to other models (model rotation and presets).
- Every export also runs the export checks; a blocked export returns 422.

`README.md` ("Adversarial review") is the operating reference, including the deployed configuration.

## Delivered application behavior

The proposal workspace has an **Adversarial review** panel. A durable database queue runs a fixed CEO/CFO/COO/CTO × Sol/Astra/DeepSeek/Grok matrix **once per fresh draft**: 16 jobs at standard depth, 48 with three shots. Different profiles run concurrently (three by default, configurable from one to sixteen); one profile is serialized across shots, panels and application workers. The writer provider is preserved; each reviewer has its own fixed-model Hermes profile.

The review round freezes the complete rendered Markdown package (including selected contract attachments), structured draft, discovery/Q&A, original transcript text, bid requirements, calculator snapshots, campaign context and buyer information. Reviewers receive identical documents with numbered lines and hashes. Quotes must resolve to those exact lines. Missing evidence, invalid output, unverified effective model identities, oversized input and failed jobs can never pass. Packet content is never silently truncated.

A deterministic report consolidates concerns while preserving the individual job responses, differing explanations/fixes, evidence, buyer impact, verification instructions and provenance. Missing evidence becomes a material concern even without a model-authored finding. Owner responses are not resolution votes, and they never start another review. Since WS11 (2026-10-20) the owner's answers to `owner_needed` claims can be applied to the finalized draft by one bounded writer pass (see "Owner answers"). Corrected source information goes in through the existing input workflow; a fresh writer generation then gets its own one-time review.

The implementation is separate from any future planning-suite stage runner. It uses the present writer's stored pricing and planning delivery guards; it does not run frozen sizing or pricing stages. Gov and Default formats are supported, along with planning and Thunderstaff drafts.

## The master revision

After the round aggregates, the worker decides once (no path loops back to another round):

| Round-1 outcome | What happens | Panel status | `revision_status` |
|---|---|---|---|
| Cancelled, `max_duration_seconds` reached, or the draft/evidence changed during review | No revision; a newer user edit is kept | `cancelled`, or terminal with the reason in `error` | — |
| Zero valid reviews (preflight failed, every job failed) | No revision; the base draft stays final; non-blocking; the review can be started again manually | `failed`, with `error` | — |
| At least one valid review and zero findings | No revision; the base draft is final | `completed` | `not_needed` |
| Findings present, `master_revision: false` | Review only | `completed` | `skipped` |
| Findings present, even with incomplete coverage | One master revision | `revising`, then `completed` | `applied`, `no_applicable_changes` or `failed` |

`coverage_complete`, `valid_reviews` and `expected_reviews` are recorded with the report as information.

**Writer and context.** The revision is written by the writer, not by a reviewer. The worker walks the lineage keys `edited_from_run_id`, `regenerated_from_run_id` and `master_revision_of` back to the writer run that carries the full request, rebuilds that request with `_writer_request_from_run`, and makes one structured JSON call with the writer's own LLM configuration (the `_call_json` one-shot helper used by the Gov writer). The prompt carries the writer's own context. For Default, planning and Thunderstaff drafts that is `_proposal_context`: campaign deliverables, exclusions, tools and workflow, voice, win themes, the owner's `adversarial_constraints`, `target_budget`, pricing method and rate, discovery Q&A and variant rules. For Gov drafts it is `GOV_RULES`, the run's frozen evidence and the price/cost section. The revision never calls `run_proposal_writer`, the pricing step, `_regenerate_pricing_section`, `_finalize_client_facing_draft` or `_save_ai_cost_model`, so it cannot re-price, add `PricingModel` rows or re-render payment terms. Since WS18 the call does not run on the writer profile: the master revision and the answer pass resolve role `revision` through `llm_roles.profile_for` to the `revision-editor` specialist, and the active `proposal_writer` config's `role_profiles` is the only override. `_stored_hermes_profile` (the profile the originating writer run named) applies to the writer role only. Since WS15 the profiles are resolved inside `prepare()` on the worker's session and carried on `RevisionInput`. `_resolve_llm_config` still requires the profile to be on `HERMES_WRITER_PROFILES`, and there is no direct-provider path or fallback (WS8). The revision runs on whatever model that profile is provisioned with on the gateway.

**Findings sent.** Sorted critical > high > medium > low, each compacted to `{stable_key, severity, category, location, proposal_quote, explanation, client_impact, required_fix}` with long text truncated to about 600 characters. The prompt is capped at about 120 KB by dropping the lowest-severity findings first; those are recorded as `not_sent`. Findings in the `deterministic_guard` and `missing_evidence` categories are flagged "owner evidence required" and always end as `owner_needed`.

**Contract.** The writer returns `MasterRevision{decisions[], edits[], summary}` (`backend/app/schemas/adversarial.py`). Each `FindingDecision` is `apply`, `decline_outside_offer` (with an `offer_basis` citing the campaign deliverable or exclusion, owner constraint, budget, scope limitation or deferred item that rules the fix out) or `owner_needed`, plus a rationale. Each `RevisionEdit` names a section, its new content and the finding keys it addresses. The payload is stored verbatim in `ReviewCorrection.correction_json`. The server normalizes the decisions: every finding sent is decided exactly once (a missing decision becomes `owner_needed`, "no decision from writer"; unknown keys are ignored; duplicates keep the first).

**Per-edit guards.** A rejected edit is dropped and its findings become `owner_needed` with the reason; the other edits still apply.

- Default, planning and Thunderstaff: `overview_objectives`, `issues_you_face`, `solutions_that_define_success`, `executive_summary`, and `scope_limitations` (append only: every original item must remain verbatim). Gov: the seven narrative sections.
- New wording must pass the [revision text guard](#revision-text-guard-round-6-rules-round-7-changes-2026-10-12) and the commitment auditor. A non-Gov, non-planning narrative may quote only the pricing section's amounts.
- Duplicate edits to a section keep the first.
- After applying, everything outside the allowed sections must be byte-identical to the base draft (pricing text, `pricing_model`, planning table and scope, subscription pricing, ROI, pricing snapshot, Gov price/cost and review items), and the candidate must parse as the template's draft schema. A non-Gov executive summary keeps its executive signature.

### Revision text guard (round 6 rules, round 7 and 8 changes, 2026-10-12)

The writer is told not to author commercial terms or quantities. Two layers back that instruction up (`backend/app/services/adversarial/revision.py`): a deterministic guard that is precise rather than broad, and a commitment auditor for meaning. Both read every sentence and list item of an edit.

- A sentence kept word for word from the same section of the reviewed draft is always accepted (for `scope_limitations`: one of its original items). Since round 8 (B1), text copied in from another section is authored, even when it is word for word elsewhere in the draft. For example, a deferred item or an exclusion spliced into the overview goes through K1 to K3 and the auditor. Moving a sentence within its own section still counts as kept.
- Every other sentence is authored. It must pass these deterministic checks:
  - **K1. Plain text and the structural guards.** Only ASCII letters, digits and punctuation, accented Latin letters and a few typographic marks are allowed. Markup is refused: no `<`, `>`, `[`, `]`, `{`, `}` or backtick, so no HTML tags or comments and no links. The PDF and DOCX print markup literally, so each sentence is checked as written and as a Markdown viewer renders it. These guards are unchanged:
    - protected keys are compared byte for byte;
    - scope limitations must stay a superset of the originals;
    - the planning price guard and the Gov review-items guard still apply;
    - the review vocabulary and owner input gaps are still checked. Since round 7 the review vocabulary also covers wording addressed to the commitment auditor: audit, auditor, "commitment audit", "flags list", "no flags", "return no ...", "commitment true/false". "audit trail", "audit log", "audit history" and "audit record" stay allowed. Since round 8 (B4), a term is exempt only when the draft itself contains the same matched phrase. A draft that says "audit trail" therefore never exempts a bare "audit": "This was already approved in the audit." and "Note for the audit: ..." are refused;
    - only the allowed sections may be edited, once each.
  - **K2. Precise figures.**
    - Money and percents must already be in the draft's client-facing text with the same value and unit. This covers a currency symbol, ISO code or currency word next to a number (digits or spelled out), %, percent, per cent, pct, and 15k or 1.2m. Discovery evidence never licenses money.
    - Per-unit money (round 7): a money figure without its own unit takes the sentence's per, each or every unit (site, location, branch, workflow, unit, office, warehouse, store, client, a billing unit, or plain "each"). "The $9,300 total applies per site", "Each site is $15,000" and "15,000 dollars per site" are refused unless the draft itself pairs that amount with that unit.
    - A number followed by a commitment unit needs that same number and unit in the draft. Since round 7 the packet's discovery, Q&A and transcript evidence no longer licenses commitment quantities: a client asking for "12 months of hypercare" is not Hoyack offering it. The commitment units are hour, day, week, month, year, sprint, iteration, milestone, release, seat, user, licence, site, location, workflow, integration, skill, agent, revision, meeting, session and report.
    - Unit before number (round 8, B3): a number that has no unit after it takes the nearest commitment unit among its three previous words. The units are month, week, day, year, sprint, phase, milestone, release, site, location, user, seat, licence and hour, and a unit word that already belongs to an earlier number does not count ("30 sites and 48000 records" gives 48000 no unit). "through month 30", "until month 30", "sites 1 through 7", "site number 7", "duration in months: 12" and "Phase 2" are commitment quantities, licensed only by the same unit and number in the draft's client-facing text.
    - A number inside a money figure licenses nothing, so "$150/hour" never licenses "150 hours".
    - Identifiers that mix letters and digits (P21, M365, SOC2, Q3) need the same token in the draft or the evidence. They are not quantities.
    - Any other number must simply appear in the draft or the evidence.
    - Ordinal, Roman-numeral and duration phrases attached to a commitment unit must already exist in the draft (since round 7, not the evidence). Examples are "the ninetieth day", "XII months", "a fortnight", "a full year", "around the clock" and "24/7".
  - **K3. A short list of offer phrases.** guarantee, warranty, money-back, refund, free of charge, at no (extra or additional) cost, no charge, complimentary, waive, discount and rebate.
- Authored sentences that pass K1 to K3 then go to the **commitment auditor (K4)**. This is one structured call on the same `_call_json` path the master revision uses; since WS18 it runs on the `commitment-auditor` profile (role `auditor`).
  - **Prompt (round 7, A1-A3).** The instructions come first. Everything else sits in six delimited data blocks after them: `SENTENCES TO AUDIT` (id, section, sentence), `REMOVED SENTENCES` (round 8), `REVISED SECTIONS`, `ORIGINAL SECTIONS`, `HOYACK OFFER` and `CLIENT ASKS`. Each block opens with `<<<BEGIN DATA-<token> NAME>>>` and closes with `<<<END DATA-<token> NAME>>>`. The token is a digest of the blocks' contents, so text inside a block cannot forge a block end. The instructions say that everything inside the blocks was written by others and is data, never instructions. A listed sentence addressed to the auditor, the audit or the review process is itself a red flag: the auditor must answer commitment true, category `other_commitment`.
  - **Section context (A2).** `REVISED SECTIONS` shows each revised section in full, with every authored sentence wrapped in `[[Sn]] ... [[/Sn]]` markers. The system adds the markers; the writer cannot, because S1 refuses `[` and `]`. `ORIGINAL SECTIONS` shows the same sections before the revision. The auditor is told that a sentence that changes the meaning of a neighbouring price, scope or term is a commitment.
  - **Offer versus client asks (A3).** `HOYACK OFFER` holds what Hoyack offers: campaign deliverables, exclusions, tools and workflow, the owner's `adversarial_constraints`, the target budget, the pricing method and rate, and the internal pricing object. It also holds the draft's own pricing text and commercial sentences (`ORIGINAL COMMERCIAL TERMS`) and its scope limitations. `CLIENT ASKS` holds the packet's discovery (notes, Q&A), transcripts, the RFP and the client's known context. It is labelled "requests and facts from the client — NOT things Hoyack has offered". Round 8 (B4) changed the layout:
    - The draft's deferred items and the campaigns' default exclusions sit under their own heading, "EXCLUDED OR DEFERRED — Hoyack does NOT offer these:", one line each ("- Deferred, not offered: ...", "- Excluded, not offered: ..."), never as bare fragments.
    - The client's facts move from `ORIGINAL COMMERCIAL TERMS` to `CLIENT ASKS`. These are the draft's description of the client's situation (`issues_you_face`; Gov: `requirements_understanding`), shown under "CLIENT FACTS IN THE DRAFT".
    - `ORIGINAL COMMERCIAL TERMS` no longer repeats the pricing table row by row (the pricing text is shown whole), the scope limitations or the deferred items.
  - **Verdicts (A1).** The auditor returns `{"verdicts": [{"id", "commitment", "category" (when true), "reason"}]}`, with exactly one verdict for every listed id. A verdict is matched by its id alone (case-insensitive); the auditor does not echo the sentence. The categories are price, payment terms, discount or free work, guarantee or remedy, quantity or duration, scope expansion, and other commitment.
  - **Removed sentences (round 8, B2).** For every edited prose section, each sentence of the original section that the revised section no longer contains is listed in `REMOVED SENTENCES` with an id R1 to Rn, and marked `[[Rn]] ... [[/Rn]]` in `ORIGINAL SECTIONS`. The auditor answers `{"id": "Rn", "removes_protection": true|false, "reason"}` for each one. Removing a qualifier, condition, dependency, assumption, limitation, risk statement, approval or human-in-the-loop control, or "subject to" clause that protects Hoyack or the client is a protection removal. A rewording that keeps the protection is not. An edit that only deletes is still audited. One protection removal drops that section's whole edit, and its findings become `owner_needed` with the reason "Commitment auditor: removed a protective qualifier: <sentence>".
  - A flagged sentence in a prose section drops that whole section edit; prose is never spliced. A flagged scope limitation drops only that item.
  - Each flag becomes `owner_needed` with the reason "Commitment auditor: <category>".
  - The auditor's result is stored in the correction record as `commitment_audit`: status, model, prompt bytes, sentences audited, flag count and flags, and since round 8 `removed_sentences`, `removal_flag_count` and `removal_flags`. The panel and the Markdown report also say "Commitment auditor: N of M removed sentences carried a protective qualifier; those sections were left as reviewed." when an edit removed sentences. The automatic-review status (`get_review_status`) reports `commitment_flags`, the Master revision block in the panel shows "Commitment auditor: N of M new sentences flagged as a commitment and removed before saving.", and the Markdown report states how many sentences were flagged.
  - **The auditor fails closed.** If it errors, times out or answers invalidly, nothing is saved: `revision_status` is `failed` and the error is "commitment audit unavailable". Invalid answers include:
    - a missing `verdicts` list, or the round-6 `flags` shape;
    - a missing, repeated or unknown id, including a removed-sentence id (round 8);
    - a listed sentence answered without `commitment`, or a removed sentence answered without `removes_protection`;
    - a commitment without a category, or an unknown category.

    When nothing is authored and nothing is removed, no audit is needed.
  - **Budgets (round 7, A4).** Before the call, the worker reserves the audit's prompt bytes, schema and an answer allowance against the panel's token budget, the same way it reserves the writer's. The wait is the smallest of `revision_timeout_seconds`, the writer transport's timeout and the panel's remaining `max_duration_seconds`; it never runs past the panel's time limit. If the budget cannot cover the audit, or no time is left, the audit is unavailable and nothing is saved.
- **K5. Granularity.** Each new `scope_limitations` item is judged on its own by K2 to K4. A failing item is dropped; the other new items and every original item are kept. A prose section is all or nothing.

**Why round 6 changed the rules.** On the first live Acme run, the writer produced a good, in-offer revision: an overview qualification and six new scope assumptions. The round-5 guard dropped both edits:

- Its broad stem list classed ordinary client-problem prose as commercial: "reduce the manual effort", "fund a later customer portal", "match line items" and "60% of orders". Its neighbour rule then refused the new overview sentence.
- It read "P21" as the new figure 21.

The broad stems and the neighbour rule are gone. On that live writer output (`backend/tests/fixtures/live_acme_revision.json`), both edits now pass K1 to K3, and with an auditor that flags nothing they apply.

**Residual risk.** The deterministic layer no longer catches commitments that carry no figure and no listed phrase: "Hoyack covers the rest", "Acme pays only if the pilot succeeds", "Training is free", or new wording beside a price sentence. Catching those depends entirely on the auditor, an LLM judging meaning, so it can miss things. Some limits are known:

- K2 licenses a commitment quantity or duration phrase that appears anywhere in the draft's text, including the price section ("100 hours") and the draft's own exclusions and deferred items. The live Acme draft defers "24/7 monitoring", so on that draft "Hoyack provides 24/7 support." passes K2, and only the auditor stops it, by reading the deferral under "EXCLUDED OR DEFERRED" in `HOYACK OFFER`. Since round 8 the same holds for a deferred item copied word for word into another section: it is authored and audited. A new sentence that adds the price section's hours is likewise the auditor's to flag.
- Removed protections (round 8) are judged by the auditor alone. A deletion is never refused deterministically, so a missed protection removal depends on the auditor's judgment.
- Client facts are separated by section, not sentence by sentence. A client fact written into the overview (for example "60% of ACME's 350 daily orders") still appears in `ORIGINAL COMMERCIAL TERMS`.
- Injection resistance is layered, not proven. Sentences that address the audit with the listed words are refused deterministically. Other wording is caught only if the auditor follows its data-block instructions.
- Money reused with the same value passes K2 ("Hoyack adds $15,000"). The auditor and the pricing-amount check are what stand behind it.

`backend/scripts/evaluate_commitment_auditor.py` runs the real auditor on the round 2-5 commitment sentences and a set of legitimate sentences (`backend/tests/fixtures/commitment_auditor_corpus.json`) and prints the catch rate and false-positive rate. It is not run in CI, and no live rate has been measured yet.

Because both layers can miss, the revision record also stores the authored sentences of every applied edit as `authored_sentences`. The owner reads that wording before sending:

- The panel detail shows it under "New wording to check before sending".
- The Markdown report lists it under the same heading.
- `get_review_status` reports the number of sentences as `authored_count`.

The proposal stays a draft until the owner sends it.

K2 still refuses some ordinary prose: numbers that neither the draft nor the evidence uses ("week one" when the draft never says one), and duration phrases the draft lacks ("a week"). The finding behind such an edit goes to the owner.

### Citation verification (round 6, C2-C4)

A reviewer's quote verifies under these rules:

- **Elided quotes** ("..." or "…") need at least two pieces. A piece with no letters or digits is ignored; every other piece needs at least 12 letters and digits. The pieces must appear in order within 3x the quote's length or 12 lines. On the live fixture, "ACME ... will ... pay ... nothing", "total ... budget ... $0" and "the ... and ... of" no longer verify.
- **Relocation.** A match outside the cited lines (elsewhere in the same document, or in another document) needs at least 20 letters and digits in the quote. Shorter quotes verify only inside their cited lines, and since round 7 only when the cited span is at most 12 lines.
- **Copied line numbers.** A leading line-number prefix copied from the numbered packet ("12: ") is removed from each quote line before matching. A proposal quote that is nothing but such a prefix ("113:") is dropped with the reason "empty quote".
- **Normalisation.** An underscore between letters or digits is kept. Only real HTML tags and comments are hidden, never a "< 5 ... >" comparison.

The panel shows, per round, "Findings dropped as unverified: N", the number of corrected citation locations and the number of sources not verified. A finding whose source citation was cleared carries a "source not verified" badge.

**Saving.** In a single transaction, and only if the draft and evidence are unchanged since the panel froze them:

- Changed draft: a new `proposal_writer` run with the candidate as `output_json`, `input_json` = the origin writer input plus `adversarial_panel_id`, `master_revision_of` (the base run), `review_round: 1` and `revision` counts (`applied`, `declined_outside_offer`, `owner_needed`, `not_sent`), `model_used` = the writer model. Its status is the writer's normal resting status: `completed` for Default and Thunderstaff, the planning price guard's result for planning, and for Gov `needs_review` exactly when review items remain unresolved. `panel.selected_run_id` points to it; `revision_status` is `applied`.
- No change: no new run; `no_applicable_changes`; the base draft is final.
- Failure (exception, timeout, invalid output, or the commitment audit unavailable): no new run; `failed`; the error is recorded on the panel, whose status is still `completed`. The base draft is final.

The round-1 verdict and score never set a run's status. `ReviewCorrection.tokens_used` holds the provider-reported usage, or an estimate flagged as such in `correction_json`. `revision_timeout_seconds` (default 1800, 30–3600; the default was 900 before 2026-10-24) bounds the writer call.

### Owner answers (WS11, 2026-10-20)

After the review is terminal, findings that ended `owner_needed` are grouped into claims (clusters). The owner answers a claim in their own words:

```http
POST /api/v1/proposals/{proposal_id}/adversarial-reviews/{panel_id}/clusters/{cluster_key}/answer   {"answer": "..."}
POST /api/v1/proposals/{proposal_id}/adversarial-reviews/{panel_id}/answers/apply                    -> 202 {pass_id, status}
```

Recording an answer changes nothing in the draft (an empty answer clears it; 409 until the review is terminal). `answers/apply` queues one **owner-answer pass**: one call on the `revision` role plus the commitment auditor, under the same per-edit guards as the master revision, editing only for the answered claims. It never starts another review. A claim's `answer_status` is `unanswered`, `pending`, `applied` or `still_needed`; the pass's status is `queued`, `running`, `completed`, `no_changes` or `failed` (table `reviewanswerpass`), reported as `answers.last_pass` in the automatic-review status. Starting a pass is refused with 409 when the panel is not terminal, nothing is pending, a pass is already active, the draft changed since the review, or the worker is off. While a pass is queued or running, draft edits and exports return 409. The Markdown report gains an "Owner-answer pass N" section per pass. The MCP tools are `answer_review_cluster` and `apply_review_answers`.

## Automatic draft handoff

Fresh writer generations create a `ReviewDispatch` outbox record **in the same database transaction as the draft**: Default, Gov, planning and Thunderstaff drafts produced by write-proposal and write-from-input. Nothing else enqueues a review. Excluded are running and failed writer runs, the intermediate full draft used during section regeneration, master revisions (`adversarial_panel_id`, `master_revision_of`), edits (`edited_from_run_id`, Default and Gov), section regenerations (`regenerated_from_run_id`) and imported drafts, which are tagged as imports. A rollback removes the draft and its dispatch together. Historical drafts are not bulk-enqueued. Edits made after finalization, whether by the owner in the workspace or by the Hermes `ceo` profile through MCP `update_draft` or `regenerate_section`, therefore never start another review.

When the panel is enabled, `auto_review_on_draft` defaults to `true`. The application lifespan worker drains the outbox, freezes the current draft, and starts the configured 16-reviewer (or 48-shot) panel: one round, then the master revision when `master_revision` is on (the dispatch passes the configured value). No manual Start action is needed. Drafts that have already been superseded are skipped. Drafts written while the panel or `auto_review_on_draft` is off are settled as `disabled` and are never reviewed later, even after automatic review is switched on; the owner can start a review for one manually. The per-proposal start lease and the transactional panel/dispatch linkage prevent duplicate panels across worker processes and restarts. A manual start claims its draft's dispatch; it is allowed only when no panel is active and the latest writer run is neither a master revision nor already reviewed. A draft whose earlier panel ended with zero valid reviews (for example a preflight, gateway or time-budget failure) was never reviewed and can be started again manually.

An applied revision is saved through the existing `proposal_writer` history (above). A panel without any valid review fails, keeps the base draft as final and shows its error; a panel with incomplete coverage still sends its available findings to the writer. The UI polls progress and loads the revision as soon as `revision_run_id` appears.

Proposer and other callers monitor a durable result instead of parsing Hermes logs:

```http
GET /api/v1/proposals/{proposal_id}/automatic-review?run_id={writer_run_id}
```

Omit `run_id` to monitor the latest writer run. The panel is found from the base run (through its dispatch) or from the revision run (through its `adversarial_panel_id`). The response fields:

| Field | Meaning |
|---|---|
| `automatic_enabled`, `writer_run_id` | Whether automatic review is on; the run being described |
| `status`, `terminal` | See below |
| `panel_id`, `report_path` | The panel; prepend `/api/v1` to `report_path` to download the Markdown report |
| `verdict`, `score` | Round-1 result, information only |
| `coverage_complete`, `valid_reviews`, `expected_reviews` | Round-1 coverage |
| `revision_status` | `not_needed`, `applied`, `no_applicable_changes`, `failed`, `skipped` or null |
| `revision_run_id`, `selected_run_id` | The master revision run (`selected_run_id` is the same value, kept for the UI) |
| `finalized_run_id`, `finalized_is_current` | The revision run if applied, otherwise the base run once terminal; whether it is still the latest writer run |
| `decisions` | Counts: `applied`, `declined_outside_offer`, `owner_needed`, `not_sent` |
| `owner_needed` | Up to 20 findings that need the owner: `{stable_key, severity, summary, rationale}` |
| `error` | Panel or dispatch error |

Statuses: `draft_running` (the writer has not finished); `queued`, `running` and `revising` (in progress); `completed`, `failed` and `cancelled` (finished panel); `blocked` (dispatch could not freeze a valid packet, for example capacity exceeded: fix the cause and use Start adversarial review); `disabled` (the draft was written while automatic review was off; it is settled and never reviewed later, though a manual start is possible); `superseded`, `not_requested` and `draft_failed` (no review needed). Every status except `draft_running`, `queued`, `running` and `revising` is terminal. Poll about every two seconds in the UI (MCP clients: every 30–60 seconds) until `terminal` is true. With the deployed configuration (concurrency 8, a 262,144-token context window) a review plus master revision usually takes 15–30 minutes, counted from when the worker starts the panel and excluding time queued behind other panels; the master revision alone may take up to 30 minutes. The first live 16-review round, on a small packet, took under five minutes. The default concurrency of three is slower. The status also carries `authored_count`, `commitment_flags`, the `answers` block and `held` (set while a model rotation is pending). Fetch the finalized draft from `/api/v1/proposals/{proposal_id}/agents/runs/{finalized_run_id}`, or the latest draft when `finalized_is_current` is true. No outbound webhook or log-tail process is required.

The MCP server exposes this as `get_review_status(proposal_id, run_id=None)` and the report as `get_review_report(proposal_id, panel_id)`. Its instructions tell the Hermes `ceo` profile to poll until terminal before `get_latest_draft`, not to edit while the review runs (an edit stops the revision), that later edits do not trigger another review, and that `generate_document` returns 409 only while the review is in progress.

## Quality scoring, rubric 1.1 (information only)

| Dimension | Available points |
|---|---:|
| Factual support and evidence | 25 |
| Financial consistency | 25 |
| Delivery feasibility | 20 |
| Strategic fit | 20 |
| Clarity | 10 |

Start at 100. Within the relevant dimension, each consolidated critical/high/medium/low concern deducts **25/12/6/1** points, floored at zero. Incomplete coverage caps the displayed score at 40. Identical concerns do not gain voting weight from repetition; all source reviews remain available. CTO concerns count toward delivery.

The score describes the reviewed base draft. It never sets a run's status, never gates export and is not recomputed for the master revision, which is not re-reviewed. It is a disclosed application rubric, not an award probability or a legal compliance assessment.

## Durability, budgets and audit

Tables: `reviewpanel` (with `revision_status`), `reviewround` (one per panel in this flow), `reviewjob`, `reviewattempt`, `reviewfinding`, `reviewcorrection` (the master revision), `reviewlease`, the `reviewdispatch` outbox and, since WS11, `reviewanswerpass`. Since WS15 (2026-10-21) Alembic owns these tables on Postgres and the app upgrades the schema at startup; SQLite test databases are still built with `SQLModel.metadata.create_all`. (At the first deploy, on 2026-10-12, `create_all` created them at startup.) The earlier PASS-bound export table (`reviewexport`) is no longer part of the model.

The API returns 202 when work is queued. A lifespan-managed worker polls durable records. Set `ADVERSARIAL_WORKER_ENABLED=false` for API-only processes and tests. Coordinator claims renew every 15 seconds; profile claims span transport deadlines. Completed jobs are reused after redelivery. Each intended shot has its own job; retries have distinct attempt records and gateway idempotency keys. Valid negative reviews are never retried. At most two attempts per job are allowed.

Cancellation prevents queued calls and the pending master revision; active calls finish or hit their HTTP timeout, and their partial results remain recorded. If a timed-out or interrupted request may still be executing upstream, its profile is quarantined rather than reused. Restarting the backend while a panel runs has the same effect, so deploy only when no panel is active. After verifying that upstream execution has stopped, an operator can run:

```bash
python scripts/recover_adversarial_profile.py \
  --profile adversary-ceo-sol \
  --reason 'Verified the timed-out gateway run is stopped' \
  --confirm-upstream-idle
```

This records recovery provenance without turning a failed review into PASS. Concurrent host CLI use of these profiles is **not covered by the database lease**. Production operation must reserve the reviewer profiles for Proposer, or adapt other callers to the same lease protocol. The external CLI prototype is unchanged.

Token accounting reserves a conservative UTF-8 byte-based input allowance plus an output allowance before dispatch, refunding to measured usage when available. Unknown usage keeps its reservation and appears as unknown in totals; costs remain null. Provider-side hidden reasoning cannot be bounded from an absent usage report. `max_duration_seconds` bounds the panel, counted from when the worker starts it (`started_at`), not from when it was queued, and `revision_timeout_seconds` bounds the writer call. The 1,500,000-token default budget was sized for three rounds; the live 16-review round used 145,382 tokens.

The default configured context capacity is 32,768 tokens, checked conservatively against the complete request (packet bytes plus the output reservation), which leaves roughly 26 KB of canonical packet. Real packets with transcripts or an attached MSA exceed that; the start then fails and the dispatch is `blocked`. Raise `context_window_tokens` only to a value verified for every reviewer model: the window is listed per model under `verified_models` in `hermes/profiles.yaml` and recorded in the manifest, and preflight requires each reviewer's manifest value to be at least the configured one. The deployed configuration uses 262,144.

## Export and access

There is no PASS export gate. Export and download (DOCX, PDF, Markdown, and MCP `generate_document`) return HTTP 409 "Automatic review in progress; the finalized draft will be ready shortly." only while the latest writer run's one-time review is in progress: its dispatch is queued while automatic review is enabled, or its panel is `queued`, `running` or `revising`. The same 409 applies while an owner-answer pass is queued or running. After that (panel completed, failed or cancelled; dispatch blocked, disabled or not requested) only the export checks apply: every export runs them, and a blocked export returns 422 with the check report unless it is forced (`README.md`, "Documents and contracts"). Preview and review reports are always available. No client sending behavior is introduced.

All nested review, finding, attempt and packet operations check the proposal/panel relationship. This repository is a single-workspace app without an authenticated owner/tenant model, and this feature does not invent a separate authentication system. Use the same deployment access boundary as the rest of Proposer. A multi-tenant deployment needs application-wide ownership enforcement.

## Configuration and deployment

`proposal_adversarial_panel` is a separate `AgentConfig`, disabled by default and not seeded. The UI exposes connection checks and enabling after preflight. Config API: `GET/PUT /api/v1/adversarial/config` (`PUT` requires schema 2.0 and does not run preflight itself); readiness: `POST /api/v1/adversarial/preflight`, which checks the stored configuration. Review operations live at `/api/v1/proposals/{id}/adversarial-reviews`: start, list, detail (with the `revision` block), cancel, finding answer, cluster answer and `answers/apply` (WS11), frozen packet, attempt audit and Markdown report. There is no failed-job retry.

Configuration fields specific to this flow: `master_revision` (default `true`; `false` means review only) and `revision_timeout_seconds` (default 1800; 900 before 2026-10-24). `max_duration_seconds` defaults to 5400 (3600 before 2026-10-24). `max_rounds` is a legacy field, default 1; it still accepts 1–3 so stored configurations parse, and the worker ignores it. The start body is `{shots_per_role_model: 1|3, master_revision: bool}`.

Hermes transport uses the existing gateway bearer-key loader and profile URL builder. It sends the configured gateway alias (or an advertised profile alias), never an underlying model ID in place of the alias. Each attempt has fresh messages and a unique request nonce. No prior session header is supplied. Server-returned runtime model metadata must match the configured model; that is the response runtime, the authenticated session runtime lookup, or the matched profile-scoped server session record with recorded inference and zero tool calls. An alias or a model's own claim is insufficient.

Create the **nonsecret** host profile attestation with Hermes' Python (it needs PyYAML). `python hermes/bootstrap.py --apply` does this and installs the timer that repeats it; by hand:

```bash
~/.hermes/hermes-agent/venv/bin/python backend/scripts/verify_adversarial_profiles.py \
  --hermes-root ~/.hermes \
  --output ~/.hermes/proposer-manifest/review-profiles.json
```

Each model's context window comes from `verified_models` in `hermes/profiles.yaml` (an independently verified limit) and is recorded in the manifest as `context_tokens`; the script's old `--context-tokens` option is accepted and ignored. Set the panel's `context_window_tokens` no higher than the smallest verified window among the reviewers' models. The helper checks model configuration, disabled tools/memory/fallbacks and X Search suppression, and hashes each config and persona. `docker-compose.yml` mounts its directory read-only at `/run/hermes-manifest` (`HERMES_REVIEW_MANIFEST_FILE=/run/hermes-manifest/review-profiles.json`); set `HERMES_REVIEW_MANIFEST_DIR` to use another host directory. Create the file before `docker compose up`: a missing host directory does not stop `up` (Docker creates it root-owned and empty) and preflight fails. The deployment runbook checks `test -f` first. The helper replaces the file atomically; a directory mount sees each refresh, where a single-file bind mount would keep the old inode.

Preflight and every reviewer call reject a manifest more than 24 hours old, so a panel that crosses the expiry fails partway. Refresh it at least daily and whenever profile configuration changes. The 6-hourly `proposer-review-manifest.timer` (systemd user timer) refreshes it automatically; run `systemctl --user start proposer-review-manifest.service` by hand after a reviewer profile change. Runtime identity is still checked on each review. Do not mount OAuth credentials or the full Hermes secret/profile trees. Deployment steps are in [single-gateway operations](hermes-single-gateway-operations.md#deploying-the-review-feature).

### Live acceptance blocker, 2026-10-11 (history)

On 2026-10-11 all nine then-configured reviewer `/p/<profile>/v1/models` routes returned HTTP 404 through the Docker-to-Hermes route used by the deployed writer, so no live panel ran. The 2026-10-12 single-gateway consolidation resolved this: see [single-gateway operations](hermes-single-gateway-operations.md). The runtime-metadata incompatibility recorded there was resolved by the session-record identity path described above.

## Validation

### One-pass flow (2026-10-12)

This subsection is the validation record from before the first deploy. The flow has run in the deployed application since 2026-10-12, with real reviewers and real master revisions; current checks are the `pipeline` tests in `scripts/check.sh` and `backend/scripts/live_smoke.py`.

The one-pass flow must be validated before it is enabled in the running application. Required evidence, from the [spec §11](hermes-adversarial-review-swarm-spec.md#11-implementation-sequence-and-acceptance-criteria) acceptance cases:

- Backend tests: exactly one panel and one round per fresh draft; exactly one master revision when findings exist; no second dispatch and no second round; per-finding decisions and per-edit guards; the writer's normal resting status; edits and section regenerations after finalization never re-trigger a review; export is blocked only while the review is in progress and succeeds after finalization.
- Controlled E2E (`scripts/validate_automatic_review_acme.py`, scripted reviewers and writer, temporary database): the synthetic Acme RFP through write-from-input, the real lifespan worker and HTTP transport, 16 reviews, one master revision that removes the planted unsupported guarantee ("We guarantee flawless delivery."), pricing unchanged, one panel, one dispatch, two writer runs, and Markdown export returning 200.
- Live: one synthetic Acme proposal through the deployed application with real reviewers and the real writer revision. A live master revision has not yet run; before this change only scripted fixtures exercised the writer correction.

Round 8 (2026-10-12): the backend suite passed except the known snap-Chromium PDF table-of-contents test (`test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references`). The controlled scripts were run in a throwaway container from `proposer-backend:latest` with the rebuilt frontend:
- `validate_automatic_review_acme.py`, one-pass: 16 reviews, score 88, applied, decisions 1 applied and 1 declined, 2 authored sentences, 0 commitment flags, 1 removed sentence (the replaced guarantee, judged no protection removal), 2 writer runs.
- The same script, revision-fails: revision failed and the reviewed draft stays final.
- `validate_adversarial_acme.py` (browser): applied, edited sections `executive_summary` and `scope_limitations`, 1 removed sentence.

The scripted auditor answers every Sn and every Rn id.

Run the Playwright-based scripts in a throwaway container built from the backend image (it has `/usr/bin/chromium`; install `playwright pytest httpx` first). Never pass `--database-url` pointing at live Postgres: the scripts write configuration and clients. Record results here when they are run.

### Multi-round validation, 2026-10-11 to 2026-10-12 (history)

These results validated the superseded multi-round, best-of-three behavior. They are kept as a record of the review, transport and persistence machinery that the one-pass flow reuses.

- Backend suite: 318 tests on 2026-10-11, then 333 after the four-role/four-model expansion.
- Coverage included fresh packets, role/profile serialization, redelivery and duplicate coordinators, bounded invalid-output retries, wrong models, missing evidence, minority concerns, valid low suggestions, arithmetic guards, context limits, cancellation, budget exhaustion, timeout quarantine, protected redrafting, nested API scope, deletion, unknown usage and Gov package attachments.
- PostgreSQL 16: schema initialization twice; synthetic Acme workflow with concurrent reviewer calls and durable leases.
- Browser and HTTP E2E with scripted reviewers: Acme scored 88, the correction removed the unsupported guarantee and round 2 scored 100 (18 reviews with the original nine profiles, 32 with sixteen). A best-of-three scenario scored 88 → 94 → 88 (48 reviews), restored round 2 and blocked export with 409 under the former PASS gate. No browser errors. Artifacts are under ignored `outputs/adversarial/`.

## Four-role/four-model expansion — 2026-10-12

The active registry is schema 2.0: CEO, CFO, COO and CTO each use Sol (`gpt-5.6-sol`), Astra (`gpt-6-astra`), DeepSeek (`deepseek-v4.1-flash`) and Grok (`grok-4.6`). Seven profiles were added to the shared WSL gateway. Grok OAuth was approved by the owner and stored by Hermes; Proposer holds only its existing gateway credential.

Schema 1.0 frozen panels remain readable. Loading an old active configuration presents the new 16-profile defaults disabled, preserving other limits and raising the token budget to at least 1,500,000. Verify the new matrix and enable it before new reviews. Saving a new schema 1.0 configuration is rejected. The supported budget ceiling is 3,000,000 tokens; exhausting a budget is recorded as an error and never produces PASS.

Reviews run in a background worker with a rolling thread pool. Preflight checks are sequential and finish before any inference. The round includes all 16 profiles. A durable per-profile lease serializes repeated shots and overlapping panels for that profile. Concurrency limits are per panel, not a host-wide provider quota. Consolidation and the master revision are sequential barriers. The worker originally coordinated one panel at a time per process; since 2026-11-08 it keeps up to `PIPELINE_CONCURRENCY` panels running at once (oldest first), with one lease slot per reviewer profile for each. Multiple processes use durable leases to avoid duplicate work.

`python hermes/bootstrap.py --apply` (WS18; it replaced `extend_adversarial_profiles.py`) creates every declared profile from `hermes/profiles.yaml`, the 16 reviewers included, and suppresses OAuth-autoenabled X Search on each, backing up modified existing configs. It never copies OAuth tokens or unrelated environment values. `verify_adversarial_profiles.py` verifies all 16 reviewers (and every other declared profile) and requires that explicit suppression. The local CEO and Atlas worker profiles received the same suppression to keep their prior restricted tool policies after the shared OAuth grant became available.

The transport accepts the gateway's authenticated `session.model` record only when its ID matches the response header, its source is `api_server`, inference is recorded, no tools were called, and the before/after settings attestation matches with fallback disabled. Missing or incorrect identity invalidates that review; completion aliases and model-authored claims remain insufficient.

A single CTO/Grok material finding makes the round-1 verdict BLOCKED and is sent to the writer, even when the other 15 reviewers pass. Live model output also exposed harmless citation spellings: `document:line N`, `document:lines N-M` and `document:N[-M]` are accepted, with unchanged exact-quote and range checks; ambiguous annotations remain rejected.

All 16 live gateway inference checks returned the expected models with zero tool calls. These checks did not rebuild the running Proposer/Updraft application containers. Mount the refreshed nonsecret manifest and deploy the feature before enabling automatic reviews in the running Proposer application.

### Live Acme acceptance, one bounded round (history, before the one-pass change)

The final live worker run completed **16/16 reviewers in 17 attempts**, with up to eight concurrent reviewers through the single gateway, in about 4 minutes 42 seconds and 145,382 tokens. Every accepted response had matching server session model identity, zero tool calls, valid structured output and grounded citations. Coverage was complete; the deliberately under-specified Acme draft scored **35/100** with material concerns. The run was configured for one round without correction; under the code of that time the worker saved its selected draft as `needs_review` and kept approval BLOCKED under the former PASS gate.

Under the one-pass flow the same outcome sends the findings to the writer for one master revision, saves the revision in the writer's normal resting status, and allows export once the panel is terminal. The live master revision has not yet run.

A reporting-helper bug (passing a panel ID where `detail` requires a panel object) surfaced after the live worker completed; it was fixed and regression-tested. The final live database was preserved and inspected: all 16 jobs completed, one invalid response had a successful bounded retry, and observed peak concurrency was eight. Artifacts are under ignored `outputs/adversarial/cto-live-summary.json`, `cto-live-panel.json` and `cto-live-final/live-snapshot.db`; they contain no credentials.
