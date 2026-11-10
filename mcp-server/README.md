# Hoyack Proposer MCP Server

An [MCP](https://modelcontextprotocol.io) server that exposes the Hoyack proposal-writing app as
tools, so an AI assistant (Claude Desktop / Claude Code) can drive the whole workflow: manage
clients, campaigns, and contracts, run discovery, generate and edit proposal drafts, and produce
DOCX/PDF/Markdown deliverables.

It is a thin layer over the app's REST API — it makes HTTP calls to the backend, so the backend
must be running (locally or in Docker).

## Requirements

- The Proposer backend reachable over HTTP (default `http://localhost:8000/api/v1`, e.g. `docker compose up`).
- Python 3.11+.

## Install

```bash
cd mcp-server
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

This installs the `proposer-mcp` console command (and `python -m proposer_mcp`).

## Configuration

Environment variables (all optional):

| Variable | Default | Purpose |
| --- | --- | --- |
| `PROPOSER_API_BASE` | `http://localhost:8000/api/v1` | Base URL of the Proposer REST API |
| `PROPOSER_API_TIMEOUT` | `600` | Per-request timeout (seconds); large because proposal writing calls an LLM |

## Register with Claude

### Claude Code (CLI)

```bash
claude mcp add proposer \
  --env PROPOSER_API_BASE=http://localhost:8000/api/v1 \
  -- /home/hoyack/work/proposer/mcp-server/.venv/bin/proposer-mcp
```

### Claude Desktop

Add the contents of [`claude-mcp-config.example.json`](./claude-mcp-config.example.json) to your
`claude_desktop_config.json`, then restart Claude Desktop.

## Tools

Clients: `list_clients`, `get_client`, `create_client`, `update_client`, `delete_client` (cannot be undone;
refused with 409 while the client still has proposals)

Campaigns (reusable proposal blueprints — voice, win themes, deliverables, pricing assumptions):
`list_campaigns`, `get_campaign`, `create_campaign`, `update_campaign`, `delete_campaign`
(list/dict fields are passed natively and serialized for you)

Agent configs: `list_agent_configs`, `create_agent_config`, `update_agent_config`

Proposals: `list_proposals`, `get_proposal`, `create_proposal`, `update_proposal`, `delete_proposal`

Discovery: `interview_status`, `answer_interview_question`

Authoring: `run_cross_examination`, `run_pain_chain`, `write_proposal_from_input`,
`write_proposal`, `get_write_job`, `get_latest_draft`, `list_agent_runs`, `update_draft`, `regenerate_section`

Visuals (standard proposals): `generate_visuals`, `get_visuals`, `regenerate_visual`, `update_visual_slot`,
`pick_cover`, `retry_cover`. For proposals created after the cover-judge deploy, the `cover-judge` Hermes vision
profile picks the best cover automatically once the candidates are ready (or rejects them all and writes a revised
scene). `get_visuals` lists each candidate with its preview URL, who picked (`picked_by`), the judge's decision and the
retry budget. `pick_cover` records a pick the owner names. `retry_cover` starts paid image generation from the judge's
revised scene; it is not part of the automatic flow, so call it only when the owner asks.

Recordings and sources (read and review only; upload and Start transcription are the owner's actions in the UI):
`list_recordings`, `list_sources`, `review_source`, `get_definition_preview`, `create_definition_snapshot`, then
`write_proposal_from_input(definition_snapshot_id=...)`.

Planning documents (optional, versioned drafts): `get_planning_document_catalog`,
`list_planning_documents`, `update_planning_document_settings`, `generate_planning_documents`,
`get_planning_document`, `edit_planning_document`, `review_planning_document`,
`set_planning_document_selection`, and `download_planning_document`. Apply a profile only with
`apply_profile=true`; otherwise settings updates change only the fields supplied, and
`clear_max_block_hours=true` explicitly removes the cap. Generation starts from an immutable definition
snapshot and returns immediately with a background job: poll the existing `get_write_job` until `completed`
or `failed`. A failed job can retain earlier successful drafts; inspect its linked `planning_documents`
agent run for per-kind errors before deciding what to regenerate.

Generated planning content needs review. Read the exact current version before calling
`review_planning_document`; that operation records a visible **agent** review, not owner approval. Only a
reviewed version can be selected as a proposal source. Editing creates a new draft and archives previous
sources without changing old definition snapshots. Downloads render the same structured JSON as Markdown
and JSON for every kind, plus OpenAPI YAML, database ERD SVG, and Jira CSV where available. The download
tool returns content and a direct URL; it does not write local files or synchronize with Jira.

Defensible estimation: `create_estimate_baseline`, `list_estimate_baselines`, `get_estimate_baseline`,
`review_estimate_baseline`, `freeze_estimate_baseline`, `supersede_estimate_baseline` manage the baseline an engine run
can bind to (`run_engines` accepts `inputs.baseline_id` of a frozen baseline). `explain_engine_calculation` reads a run's
calculation trace (optionally one `node_id` with its children), `verify_engine_run` checks the stored hashes,
`replay_engine_run` re-runs the engines over the run's archived inputs and constants, and `list_estimate_audit` lists the
audit trail. `get_engine_run_findings` lists the evidence findings of any run, and `record_independent_check`,
`list_independent_checks` and `reconcile_independent_check` manage independent checks of a run's P50.
`list_ai_assumptions` reads the live AI catalog with original metrics, evidence and transfer limitations;
`list_compute_price_catalog` reads the internal compute catalog (an empty catalog means no reviewed prices, not zero
cost). `create_estimate_comparison`, `get_estimate_comparison` and `list_estimate_comparisons` create and read immutable
sensitivity scenarios with separate effort, schedule, internal-cost and selling-price deltas. Comparison runs cannot be
adopted or offered, even with an owner exception. `run_engines` documents the Phase 3 `ai`, `risk_model`, `compute` and
`quote_policy` inputs. Agents must not set `approved_for_offer`, invent a reviewer, or write an offer exception without
explicit owner instruction; warn/info findings stay visible without becoming Phase 4 blocks. Compute prices, labor,
delivery cost, margin, markup and comparison cost deltas are internal, not client-safe. Every request carries
`X-Proposer-Channel: mcp` so the audit records the channel.

Documents: `generate_document`, `list_documents`, `get_document_preview`,
`get_document_download_url`

Automatic review (read only): `get_review_status`, `get_review_report`. Every new draft gets one
adversarial review (16 reviewers: CEO, CFO, COO and CTO lenses across four models). The writer then
makes one master revision within what Hoyack offers, and that revision becomes the final draft;
there is no second review. `get_review_status(proposal_id, run_id=None)` proxies
`GET /proposals/{id}/automatic-review` (status, `terminal`, informational verdict and score,
`revision_status`, `finalized_run_id`, decision counts, the owner-needed list, `panel_id`).
`get_review_report(proposal_id, panel_id)` returns the panel's Markdown report, including the
master revision (applied, declined as outside the offer, owner-needed, edited sections).

Reference: `dashboard_summary`, `get_llm_status`, `get_llm_usage`, `list_msa_templates`, `get_msa_template`, `preview_msa_template`

Planning pricing (fixed-price greenfield / brownfield / audit engagements): `get_planning_catalog`,
`quote_planning_scope` price a scope without a proposal. Pass `engagement_kind`
(and optionally `planning_tier`, `planning_scope_override`) to `write_proposal_from_input` /
`write_proposal` to have Proposer size the scope and price it from the planning catalog;
implementation is never priced in a planning proposal.

Offerings (lines of business): `list_offerings` (active only; `include_inactive=true` for all), `get_offering`,
`create_offering`, `update_offering`. An offering is a campaign of kind `offering` plus a validated profile:
`key`, `match_criteria` (what a caller such as Updraft reads to decide whether a job fits), `planning`, `structure`
and `review_gate_default`. Offerings are created and changed only through these tools (`/offerings`); the generic
campaign tools refuse the offering fields. A duplicate key returns 409 and an invalid profile 422.

Fireflies (meetings): `list_meetings`, `get_meeting`, `import_meeting_to_proposal`
(requires `FIREFLIES_API_KEY` in the backend `.env`)

## Typical flow

1. `list_clients` / `create_client`, `list_campaigns` — pick a client and a campaign.
2. `create_proposal(client_id, title, campaign_ids=[...])`.
3. Discovery: `write_proposal_from_input` with pasted notes, **or** loop
   `interview_status` → `answer_interview_question`.
4. (Optional) `run_cross_examination`, `run_pain_chain`.
5. `write_proposal` / `write_proposal_from_input` (add `engagement_kind=greenfield|brownfield|audit`
   for a fixed-price planning engagement; the draft then carries `planning_table` and no
   implementation price). Writes are background jobs: poll `get_write_job` every 30-60 s until
   `completed` or `failed`.
6. Poll `get_review_status` until `terminal` is true (one review plus one master revision, usually
   15-30 minutes once the panel starts, though the master revision alone may take up to 30; not
   counting time queued behind other reviews). The panel's 90-minute time budget also counts from
   when the panel starts: stop polling about 100 minutes after the status first shows running and
   report it. Do not call `update_draft` / `update_gov_draft` / `regenerate_section` before then: an
   edit becomes the latest draft and the review stops without its master revision.
   If the status is `disabled` or `not_requested`, there is no review and the draft is already final.
   A draft written while automatic review is off is settled as `disabled` and never reviewed later,
   even after review is switched back on; the owner can start a review manually in the Proposer UI.
   A `failed` review with no valid reviews (`valid_reviews` 0) leaves the draft final and unrevised,
   and the owner can start its one-time review again manually.
7. `get_latest_draft` returns the finalized draft; refine it with `update_draft` /
   `regenerate_section` if needed (edits after finalization do not trigger another review).
   Check `owner_needed` in the status, or read `get_review_report`, for findings that need a decision.
8. `generate_document(proposal_id, format="docx")` and share via `get_document_download_url`.
   It returns 409 only while the automatic review is in progress; the review verdict never blocks export.

## Run directly (debugging)

```bash
PROPOSER_API_BASE=http://localhost:8000/api/v1 proposer-mcp
```

It speaks MCP over stdio, so it will appear to "hang" waiting for a client — that's expected.
