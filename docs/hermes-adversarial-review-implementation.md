# Adversarial proposal review implementation

Date: 2026-10-11. Feature branch: `feat/hermes-adversarial-review`.
Base: `3737bdb` (deployed Gov proposal feature). Worktree: `/home/hoyack/work/proposer-adversarial-review`.

## Delivered application behavior

The proposal workspace now has an **Adversarial review** panel. A durable database queue runs a fixed CEO/CFO/COO/CTO × Sol/Astra/DeepSeek/Grok matrix. Standard depth means 16 jobs per round; three shots means 48. Different profiles run concurrently (three by default); one profile is serialized across shots, panels and application workers. Dispatch order rotates the model families between rounds. The writer provider is preserved; each reviewer has its own fixed-model Hermes profile.

Every round freezes the complete rendered Markdown package (including selected contract attachments), structured draft, discovery/Q&A, original transcript text, bid requirements, calculator snapshots, campaign context and buyer information. Reviewers receive identical documents with numbered lines and hashes. Quotes must resolve to those exact lines. Missing evidence, invalid output, unverified effective model identities, oversized input and failed jobs cannot pass. Packet content is never silently truncated.

A deterministic report consolidates concerns while preserving the individual job responses, differing explanations/fixes, evidence, buyer impact, verification instructions and provenance. Missing evidence becomes a material concern even without a model-authored finding. Owner responses are annotations, not resolution votes: supply corrected source information through the existing input workflow and re-review.

The current writer configuration receives the report and frozen evidence for **prose-only** correction. The legacy writer's four narrative fields and seven Gov narrative sections are eligible. Pricing, source records, counts, tables, exclusions, credentials and contract attachments are retained unchanged. New numerical commitments are rejected. A correction creates a separate candidate, rather than replacing the current draft mid-review. Reviewers in the next round receive the new package without prior findings or other reviewers' responses.

The loop stops at unanimous valid PASS with clear deterministic guards, three rounds, cancellation, budget exhaustion, an external edit, a failed reviewer, or no safe prose correction. It selects the highest-ranked fully reviewed candidate and records it as a new writer revision. A blocked candidate remains `needs_review`. Failed/incomplete panels do not produce eligible candidates. Concurrent user edits are retained instead of being replaced.

The implementation is separate from any future planning-suite stage runner. It uses the present writer's stored pricing and planning delivery guards; it does not run frozen sizing or pricing stages. Gov and Default formats are supported.

## Automatic draft handoff

New completed writer revisions now create a `ReviewDispatch` outbox record **in the same database transaction as the draft**. This covers Default, Gov, planning, Thunderstaff, imported drafts, edits and section regeneration. Running/failed writers and intermediate full drafts used during section regeneration are excluded. A rollback removes the draft and dispatch together. Historical drafts are not bulk-enqueued.

When the panel is enabled, `auto_review_on_draft` defaults to `true`. The application lifespan worker drains the outbox, freezes the current draft, and starts the configured 16-reviewer or 48-shot panel with automatic prose correction and a maximum of three rounds. No manual Start action is needed. Drafts that have already been superseded are skipped. The per-proposal start lease and transactional panel/dispatch linkage prevent duplicate panels across worker processes and restarts. A manual start also claims its draft's dispatch record.

The selected candidate is saved through the existing `proposal_writer` history as `completed` or `needs_review`. Its `adversarial_panel_id` metadata prevents recursive automatic reviews. Incomplete panels retain the original draft and surface their failure; they never invent a best-fit result. The UI polls progress and refreshes the saved draft after selection. Pending automatic work blocks export before a panel has even been created; the existing exact-package approval gate applies afterward.

Proposer and other callers can monitor a durable result instead of parsing Hermes logs:

```http
GET /api/v1/proposals/{proposal_id}/automatic-review?run_id={original_writer_run_id}
```

Omit `run_id` to monitor the latest writer revision. The response includes `status`, `terminal`, `panel_id`, `selected_run_id`, `selected_round`, `score`, `verdict`, `selected_is_current`, `report_path`, and `error`. Fetch the winning revision from `/api/v1/proposals/{proposal_id}/agents/runs/{selected_run_id}`; prepend `/api/v1` to `report_path` to download its consolidated report. A score is a ranking, not approval: a selected 94-point candidate can still require owner review.

Poll about every two seconds until `terminal` is true. `draft_running` means the writer has not finished yet. `disabled` means the durable request is waiting for configuration; it resumes when enabled. `blocked` means dispatch could not freeze a valid packet (for example, capacity exceeded); fix the cause and use Start adversarial review to retry. Finished panel states are `completed`, `needs_review`, and `cancelled`. `superseded`, `not_requested`, and `draft_failed` need no automatic dispatch. No outbound webhook or log-tail process is required.

## Quality scoring, rubric 1.0

| Dimension | Available points |
|---|---:|
| Factual support and evidence | 25 |
| Financial consistency | 25 |
| Delivery feasibility | 20 |
| Strategic fit | 20 |
| Clarity | 10 |

Start at 100. Within the relevant dimension, each consolidated critical/high/medium/low concern deducts **25/12/6/1** points, floored at zero. Incomplete coverage caps the displayed score at 40 and makes the candidate ineligible for selection. Identical concerns do not gain voting weight from repetition; all source reviews remain available.

Ranking is: PASS before BLOCKED, then highest score, then fewer material concerns, then the earlier round for a tie. A score is a disclosed application rubric, not an award probability or a legal compliance assessment. Nine valid PASS reviews and clear delivery guards are required for approval regardless of score.

## Durability, budgets and audit

New tables: `reviewpanel`, `reviewround`, `reviewjob`, `reviewattempt`, `reviewfinding`, `reviewcorrection`, `reviewlease`, `reviewexport`. `SQLModel.metadata.create_all` adds them without altering existing proposal data; validated on SQLite and PostgreSQL 16.

The API returns 202 when work is queued. A lifespan-managed worker polls durable records. Set `ADVERSARIAL_WORKER_ENABLED=false` for API-only processes/tests. Coordinator claims renew every 15 seconds; profile claims span transport deadlines. Completed jobs are reused after redelivery. Each intended shot has its own job; retries have distinct attempt records and gateway idempotency keys. Valid negative reviews are never retried. At most two attempts per job are allowed.

Cancellation prevents queued calls and corrections; active calls finish or hit their HTTP timeout, and their partial results remain recorded. If a timed-out/interrupted request may still be executing upstream, its profile is quarantined rather than reused. After verifying that upstream execution has stopped, an operator can run:

```bash
python scripts/recover_adversarial_profile.py \
  --profile adversary-ceo-sol \
  --reason 'Verified the timed-out gateway run is stopped' \
  --confirm-upstream-idle
```

This records recovery provenance without turning a failed review into PASS. Concurrent host CLI use of these profiles is **not covered by the database lease**. Production operation must reserve the reviewer profiles for Proposer, or adapt other callers to the same lease protocol. The external CLI prototype is unchanged.

Token accounting reserves a conservative UTF-8 byte-based input allowance plus output allowance before dispatch, refunding to measured usage when available. Unknown usage retains the reservation and appears as unknown in totals; costs remain null. Redrafting currently has unknown provider usage and retains its reservation. This bounds application dispatch; provider-side hidden reasoning/accounting cannot be guaranteed from an absent usage report. A separate deadline bounds the loop. Default configured context capacity is 32,768 tokens, with a conservative complete-request check; deployment must attest that all three actual model contexts support at least the configured bound.

## Approval and access

A panel can require PASS before exports. Once required for a proposal, a later review-only run does not remove that gate. Preview and review reports remain available while blocked. Export/download routes check current evidence/package hashes and the frozen reviewer registry; existing old exports cannot be downloaded as newly approved artifacts. No client sending behavior is introduced.

All nested review, finding, attempt and packet operations check the proposal/panel relationship. This repository is an existing single-workspace app without an authenticated owner/tenant model; this feature does not invent a separate authentication system. Use the same deployment access boundary as the rest of Proposer. Multi-tenant deployment needs application-wide ownership enforcement.

## Configuration and live acceptance blocker

**2026-10-12 update:** the reviewer-route HTTP 404 problem has been resolved by consolidating all profiles into one local gateway. All nine reviewer routes and real inference checks passed. See [single-gateway operations](hermes-single-gateway-operations.md) for the deployed topology and remaining runtime-metadata compatibility step before full live panel acceptance. The checks below describe the original 2026-10-11 state.

`proposal_adversarial_panel` is a separate `AgentConfig`, disabled by default. The UI exposes connection checks and enabling after preflight. Config API: `GET/PUT /api/v1/adversarial/config`; readiness: `POST /api/v1/adversarial/preflight`. Review operations live at `/api/v1/proposals/{id}/adversarial-reviews`, with detail, cancellation, failed-job retry, finding answer, frozen packet, attempt audit and Markdown report endpoints.

Hermes transport uses the existing gateway bearer-key loader and profile URL builder. It sends the configured gateway alias (or an advertised profile alias), never an underlying model ID in place of the alias. Each attempt has fresh messages and a unique request nonce. No prior session header is supplied. Server-returned runtime model metadata, including an authenticated session runtime lookup or the matched, profile-scoped server session record with recorded inference and zero tool calls, must match the configured model; an alias or a model's own claim is insufficient.

Create a **nonsecret** host profile attestation with Hermes' Python/PyYAML:

```bash
python backend/scripts/verify_adversarial_profiles.py \
  --context-tokens "$VERIFIED_SMALLEST_REVIEWER_CONTEXT" \
  --output /path/to/hermes-review-profiles.json
```

Use an independently verified context limit for the installed models. The helper checks model configuration, disabled tools/memory/fallbacks, and hashes each config/persona. Mount only the output file read-only at `/run/hermes-review-profiles.json` (or set `HERMES_REVIEW_MANIFEST_FILE`). Refresh it within 24 hours and whenever profile configuration changes. Runtime identity is still checked on each review. Do not mount OAuth credentials or the full Hermes secret/profile trees. If the gateway does not expose trustworthy effective runtime metadata, production acceptance remains blocked.

**Live checks on 2026-10-11:** all nine reviewer `/p/<profile>/v1/models` routes returned **HTTP 404** through the same Docker-to-Hermes route used by the deployed writer. The nine local profile config/persona checks passed. No live nine-model panel ran. No gateway restart, profile changes, production database writes, running-app deployment, or writer/Perseus changes were performed for this feature.

Consequently, application implementation and controlled acceptance are complete, but the specification's live gateway acceptance remains open. Before enabling production, serve the nine routes with verifiable identity/tool settings, establish exclusive profile ownership, mount/refresh the nonsecret manifest, and run a full synthetic panel through the actual transport. A connection check alone does not prove upstream inference acceptance.

## Validation

- Full backend suite: 318 passing tests, including 23 panel cases and seven automatic dispatch/handoff cases.
- New coverage: 9/27 jobs, fresh packet coverage, role/profile serialization, redelivery and duplicate coordinators, bounded invalid-output retries, wrong model, missing evidence, minority concerns, valid low suggestions, arithmetic guards, context limits, cancellation, budget exhaustion, timeout quarantine, edit invalidation, protected redrafting, best-of-three selection, nested API scope, export/download gating, deletion, unknown usage, and Gov package attachments.
- PostgreSQL 16: schema initialization twice; synthetic Acme two-round workflow, 18 concurrent reviewer calls, durable leases, candidate selection and revision-bound approval passed.
- Frontend TypeScript/Vite build passed; the existing bundle-size advisory remains.
- Playwright against the actual built UI and isolated database: Acme round 1 scored 88 with a material unsupported guarantee; correction removed it; round 2 scored 100 and passed. Eighteen controlled reviews, no browser errors, desktop/mobile screenshots and a report download.

Reproduce browser acceptance in a development/test environment with pytest, Playwright and Chromium installed:

```bash
npm run build --prefix frontend
cd backend
python scripts/validate_adversarial_acme.py \
  --frontend-dist /absolute/path/to/frontend/dist \
  --output /tmp/acme-adversarial-artifacts
```

Local artifacts are under `outputs/adversarial/` in the feature worktree. These are controlled reviewer outputs, not evidence of live model acceptance.

### Automatic workflow E2E

The additional E2E sends the synthetic Acme RFP through `write-from-input`, runs the real application startup/background worker and Hermes HTTP transport against a local scripted reviewer gateway, observes the best-fit endpoint and actual browser UI, and downloads the selected proposal through the normal document endpoints. It never manually starts a panel or calls `process_panel` directly. Initial writer and correction model responses are also controlled fixtures; pricing normalization, packet creation, citations, consolidation, scoring, guarded edits and persistence are production code.

```bash
python scripts/validate_automatic_review_acme.py \
  --frontend-dist /absolute/path/to/frontend/dist \
  --output /tmp/acme-automatic-pass
python scripts/validate_automatic_review_acme.py \
  --frontend-dist /absolute/path/to/frontend/dist \
  --scenario best-of-three \
  --output /tmp/acme-automatic-best-of-three
```

An optional `--database-url` accepts a dedicated empty test database. The default is temporary SQLite. The application startup initializes the schema; production records and configuration are untouched.

Verified outcomes on 2026-10-11:

- **Pass:** 18 HTTP reviews; scores **88 → 100**; round two saved as the current writer revision; report and selected Markdown downloaded; prices unchanged; no recursive panel.
- **Best of three:** 27 HTTP reviews; scores **88 → 94 → 88**; round two restored and saved with unresolved concerns. Export correctly returned HTTP 409.
- **PostgreSQL 16:** the complete automatic pass scenario also passed against an isolated PostgreSQL database, including schema initialization, outbox, worker leases, winner persistence and document download.
- All three browser runs had zero JavaScript errors and captured desktop/mobile screenshots. Artifacts: `outputs/adversarial/automatic-pass`, `automatic-best-of-three`, and `automatic-postgres`.

Live gateway checks still returned HTTP 404 for the reviewer routes. These E2Es establish the application handoff and HTTP protocol behavior, not live model acceptance. This branch is not deployed and the existing running stack is unchanged.


## Four-role/four-model expansion — 2026-10-12

The active registry is schema 2.0: CEO, CFO, COO and CTO each use Sol (`gpt-5.6-sol`), Astra (`gpt-6-astra`), DeepSeek (`deepseek-v4.1-flash`) and Grok (`grok-4.6`). Seven profiles were added to the shared WSL gateway. Grok OAuth was approved by the owner and stored by Hermes; Proposer holds only its existing gateway credential.

Schema 1.0 frozen panels remain readable. Loading an old active configuration presents the new 16-profile defaults disabled, preserving other limits and raising the token budget to at least 1,500,000. Verify the new matrix and enable it before new reviews; do not reuse old approvals for the expanded registry. Saving a new schema 1.0 configuration is rejected. The fresh default budget is 1,500,000; three-shot runs near the context limit may need the supported 3,000,000 ceiling, and budgets still stop incomplete work without approval.

Reviews run in a background worker with a rolling thread pool: three concurrent calls by default, configurable from one to sixteen. Preflight checks are sequential and finish before any inference. Each round includes all 16 profiles; model-family queue order rotates between rounds. A durable per-profile lease serializes repeated shots and overlapping panels for that profile. Concurrency limits are per panel, not a host-wide provider quota. Round consolidation and correction are sequential barriers. The current worker coordinates one panel at a time per process; multiple processes use durable leases to avoid duplicate work.

`backend/scripts/extend_adversarial_profiles.py --apply` creates missing CTO/Grok profiles from existing reviewer templates and suppresses OAuth-autoenabled X Search on all reviewers, backing up modified existing configs. It never copies OAuth tokens or unrelated environment values. `verify_adversarial_profiles.py` verifies all 16 profiles and requires that explicit suppression. The local CEO and Atlas worker profiles received the same suppression to preserve their prior restricted tool policies after the shared OAuth grant became available.

The transport now accepts the older gateway's authenticated `session.model` record only when its ID matches the response header, its source is `api_server`, inference is recorded, tools were not called, and before/after settings attestation matches with fallback disabled. Missing or incorrect identity still blocks approval; completion aliases and model-authored claims remain insufficient.

CTO concerns about architecture, integrations, data migration, reliability, scalability and technical feasibility map to delivery scoring. Rubric 1.1 keeps the existing dimension weights and severity deductions. A single CTO/Grok material finding blocks approval even when the other 15 reviewers pass. Live model output also exposed harmless citation spellings: `document:line N`, `document:lines N-M`, and `document:N[-M]` are accepted, with unchanged exact-quote and range checks; ambiguous annotations remain rejected.

Validation: all 16 live gateway inference checks returned the expected models with zero tool calls. Controlled Acme HTTP/browser E2E passed with 32 reviews and scores 88 → 100, then with 48 reviews and scores 88 → 94 → 88; the latter restored round two and blocked export. Both browser runs had no errors. The full backend suite passed 333 tests and the frontend production build passed. Existing history, missing coverage, incorrect identity, concurrent execution and idempotent provisioning have regression coverage. Live inference acceptance is recorded separately from deterministic score expectations.

This feature remains on its isolated branch; these checks did not rebuild the running Proposer/Updraft application containers. The live Hermes profiles and OAuth grant are installed. Mount the refreshed nonsecret manifest and deploy the feature branch before enabling automatic reviews in the running Proposer application.


### Live Acme acceptance for the expanded panel

The final live worker run completed **16/16 reviewers in 17 attempts**, using eight concurrent reviewers through the single gateway. Every accepted response had matching server session model identity, zero tool calls, valid structured output and grounded citations. Complete coverage was recorded; the deliberately under-specified Acme draft scored **35/100** with material concerns, so the worker saved its selected draft as `needs_review` and kept approval BLOCKED. This was one bounded live round, not a live three-round rewrite test. The controlled HTTP/browser scenarios above cover repeat rounds and best-of-three selection.

A reporting-helper bug (passing a panel ID where `detail` requires a panel object) surfaced after the live worker completed. The helper was fixed and regression-tested. The final live database was preserved and inspected separately: all 16 jobs were completed, one invalid response had a successful bounded retry, the selected writer run existed, and observed peak concurrency was eight. Artifacts are under ignored `outputs/adversarial/cto-live-summary.json`, `cto-live-panel.json` and `cto-live-final/live-snapshot.db`; no credentials are included in the report artifacts.
