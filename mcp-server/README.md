# Hoyack Proposer MCP Server

An [MCP](https://modelcontextprotocol.io) server that exposes the Hoyack proposal-writing app as
tools, so an AI assistant (Claude Desktop, Claude Code, or the Hermes `ceo` profile) can drive the whole workflow:
manage clients, campaigns, offerings and contracts, run discovery, generate and edit proposal drafts, price with the
engines, and produce DOCX/PDF/Markdown deliverables. It registers 140 tools (as of 2026-12-08).

It is a thin layer over the app's REST API — it makes HTTP calls to the backend, so the backend
must be running (locally or in Docker).

## Shared integration pattern

The desktop server uses Streamable HTTP at `http://localhost:8810/mcp`; stdio remains
an alternative local transport for the same tools. Both adapt the Proposer REST API.
Updraft calls that REST API directly; its internal Upwork MCP client is independent
of this server and is not restricted to the Hermes Mercury profile. See the
[project integration contract](../README.md#rest-and-mcp-integration-contract) for
current boundaries and the recommended cross-app standard. For Updraft’s separate MCP endpoint on port 8811 and its operator REST clients, see the [Updraft operator guide](https://github.com/hoyackagency/updraft/blob/main/docs/OPERATOR-INTERFACES.md).

## Requirements

- The Proposer backend reachable over HTTP (default `http://localhost:8000/api/v1`, e.g. `docker compose up`).
- Python 3.12+ (the package requirement).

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
| `PROPOSER_API_KEY` | unset | A `prop_` machine key, sent as `Authorization: Bearer`. Needed when Proposer has sign-in on; make one with `python -m scripts.api_key create` in `backend/` |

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

## Remote use over HTTP

For a desktop Hermes or Claude HTTP client set the transport to Streamable HTTP,
the URL to `http://127.0.0.1:8810/mcp`, and the Authorization bearer to that
caller's delivered Proposer credential. The MCP service reaches the Compose
backend at `http://backend:8000/api/v1`. Its service credential files are
selected by `PROPOSER_MCP_TOKEN_FILE` and `PROPOSER_API_KEY_FILE`. A client
using a Proposer caller key runs with that key's organization and permissions.

To verify the connection, initialize the MCP session, list tools, then call
`list_proposals` with `{"limit": 1}`. A 401 during initialization points to
the presented credential or verification of the caller key. If initialization
works but the tool fails, check the backend API URL, the mounted backend key and
the caller's authorization. A connection refusal points to the MCP process or
port binding. A container client needs a reachable service address for its own
network namespace. Updraft's authoring bridge uses the REST base on port 8000.


`proposer-mcp-http` serves the same tools over Streamable HTTP behind a bearer token (`PROPOSER_MCP_TOKEN`) for
remote agent harnesses. Connection, timeouts, downloads and the authoring flow are in
[`proposer_mcp/docs/USAGE.md`](./proposer_mcp/docs/USAGE.md); the proposal recipe for a harness is [`proposer_mcp/docs/SKILL.md`](./proposer_mcp/docs/SKILL.md). Both, plus the
options library, are served to authenticated clients at `/docs`, `/docs/skill` and `/docs/library`, and as the MCP
resources `proposer://docs/usage`, `proposer://docs/skill` and `proposer://library`. `get_proposal_library` returns the
library as a tool result.

## Tools

Clients: `list_clients`, `get_client`, `create_client`, `update_client`, `delete_client` (cannot be undone;
refused with 409 while the client still has proposals)

Campaigns (reusable proposal blueprints — voice, win themes, deliverables, pricing assumptions):
`list_campaigns`, `get_campaign`, `create_campaign`, `update_campaign`, `delete_campaign`
(list/dict fields are passed natively and serialized for you)

Agent configs: `list_agent_configs`, `create_agent_config`, `update_agent_config`

Proposals: `list_proposals`, `get_proposal`, `create_proposal`, `update_proposal`, `delete_proposal`,
`get_msa_fields`, `get_proposal_contracts`, `set_proposal_contracts`, `get_proposal_shows`, `set_proposal_shows` (the
graphs and the at-a-glance page, with the reason for each graph that cannot be shown). `create_proposal` and `update_proposal` take
`offering_key` and `review_gate` (see Offerings) and `contract_ids` (the contracts the proposal includes, in order;
omitted on create, the offering's or the workspace's default contracts apply). `create_offering` and
`update_offering` take `default_contract_ids` (null follows the workspace, [] means none).

Discovery: `interview_status`, `answer_interview_question`

Authoring: `run_cross_examination`, `run_pain_chain`, `write_proposal_from_input`,
`write_proposal`, `get_write_job`, `get_latest_draft`, `list_agent_runs`, `update_draft`, `update_gov_draft`,
`regenerate_section`. The two write tools always queue a background job. They take `force_llm` (without it, a
failed model call is saved as a deterministic fallback draft) and `hermes_profile`; `write_proposal_from_input`
also takes `short_bid`. The API's
`short_upwork_summary`, `letter_structure`, `style_exemplars` and `planning_billing` are not exposed here.

Visuals (standard proposals): `generate_visuals`, `get_visuals`, `regenerate_visual`, `update_visual_slot`,
`pick_cover`, `retry_cover`. For proposals created after the cover-judge deploy, the `cover-judge` Hermes vision
profile picks the best cover automatically once the candidates are ready (or rejects them all and writes a revised
scene). `get_visuals` lists each candidate with its preview URL, who picked (`picked_by`), the judge's decision and the
retry budget. `pick_cover` records a pick the owner names. `retry_cover` starts paid image generation from the judge's
revised scene; it is not part of the automatic flow, so call it only when the owner asks.

Recordings and sources (recordings are read and review only; upload and Start transcription are the owner's actions
in the UI): `list_recordings`, `list_sources`, `add_note_source` (plain text such as a SOW or notes, added as a notes
source), `review_source`, `get_definition_preview`, `create_definition_snapshot`, then
`write_proposal_from_input(definition_snapshot_id=...)` or `generate_planning_documents`.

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

Engines (estimate and price with no model call): `run_engines` stores an immutable run, `list_engine_runs` and
`get_engine_run` read runs (the full run includes the internal block), `adopt_engine_run` makes a complete run the
adopted one, `get_engine_client_view` returns the client-safe numbers only, `set_engine_offer` picks the offered row
(a row that is not selectable needs the owner's `exception_reason`), `clear_engine_offer` removes it, and
`get_engine_offer_status` reports the offer, whether it is stale, and its milestones. Adopt and offer changes return
409 while an automatic review runs.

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
`quote_policy` inputs, and the story-point inputs (`bidding_methodology: "story_points"` with delivery blocks).
`approved_for_offer` is an applicability status of an AI assumption; anything else leaves the AI adjustment a
scenario only, and its rows cannot be selected. Agents must not set `approved_for_offer`, invent a reviewer, or
write an offer exception without explicit owner instruction; warn/info findings stay visible without becoming Phase 4 blocks. Compute prices, labor,
delivery cost, margin, markup and comparison cost deltas are internal, not client-safe. Every request carries
`X-Proposer-Channel: mcp` so the audit records the channel.

Documents: `generate_document`, `check_document`, `list_documents`, `get_document_preview`,
`get_document_download_url`. Every export is checked. A blocked export returns its findings (HTTP 422 from the API):
fix the draft and retry. `check_document` is the dry run: it returns the report and saves nothing.

Layout (standard PDF): `prepare_layout`, `get_layout_status`. The layout kit (chart and table candidates, tightened
sections, filler sections, pull lines) is prepared automatically after a draft settles and placed by the PDF export;
`prepare_layout` prepares one on demand and `get_layout_status` reports `ready`, `running`, `stale`, `failed` or
`absent`.

Automatic review: `get_review_status`, `get_review_report`, `answer_review_cluster`, `apply_review_answers`. Every new draft gets one
adversarial review (16 reviewers: CEO, CFO, COO and CTO lenses across four models). The writer then
makes one master revision within what Hoyack offers, and that revision becomes the final draft;
there is no second review. `get_review_status(proposal_id, run_id=None)` proxies
`GET /proposals/{id}/automatic-review` (status, `terminal`, informational verdict and score,
`revision_status`, `finalized_run_id`, decision counts, the owner-needed list, `panel_id`).
`get_review_report(proposal_id, panel_id)` returns the panel's Markdown report, including the
master revision (applied, declined as outside the offer, owner-needed, edited sections).
To act on `owner_needed` claims after the review is terminal, record each answer with
`answer_review_cluster(proposal_id, panel_id, cluster_key, answer)` (the owner's own words; an empty string clears
it), then call `apply_review_answers` once. That starts one bounded writer pass that never starts another review;
poll `get_review_status` until `answers.last_pass.status` is `completed`, `no_changes` or `failed`. Exports and
draft edits return 409 while the pass runs.

Reference: `get_company_profile`, `update_company_profile`, `dashboard_summary`, `get_llm_status`, `get_llm_usage`,
`list_contracts`, `get_contract`, `preview_contract` (the contract library, read-only), `list_msa_templates`,
`get_msa_template`, `preview_msa_template`

Planning pricing (fixed-price greenfield / brownfield / audit engagements): `get_planning_catalog`,
`quote_planning_scope` price a scope without a proposal. Pass `engagement_kind`
(and optionally `planning_tier`, `planning_scope_override`) to `write_proposal_from_input` /
`write_proposal` to have Proposer size the scope and price it from the planning catalog;
implementation is never priced in a planning proposal. Actual-hours billing (`planning_billing`) is an API option
that these tools do not expose.

Quote lines, catalog and offering items: `list_catalog_items`, `create_catalog_item`, `update_catalog_item`,
`delete_catalog_item`, `list_offering_items`, `set_offering_item`, `remove_offering_item`, `get_quote`,
`add_quote_line`, `update_quote_line`, `delete_quote_line`, `set_quote_terms`, `apply_offering_items`, `freeze_quote`,
`list_quote_versions`. A quote line is one priced thing (recurring service, one-time fee, good, license, usage) stored
apart from the draft; `scope_ref` (the scope statement the line covers) is required. Costs (`unit_cost`) are internal
and never client-facing. Editing quote lines never starts another review; while the automatic review is running, line
and terms changes are refused (409), so wait until `get_review_status` is terminal. Hours-based pricing stays in the
draft and shows in `get_quote` as read-only labor lines. `apply_offering_items` copies only an offering's required
items; optional items are a pick list to add by hand. `set_quote_terms` deposit bases: `labor_only`, `one_time_percent`,
`contract_value_percent`, `recurring_periods` (with `deposit_period`).

Offerings (lines of business): `list_offerings` (active only; `include_inactive=true` for all), `get_offering`,
`create_offering`, `update_offering`. An offering is a campaign of kind `offering` plus a validated profile:
`key`, `match_criteria` (what a caller such as Updraft reads to decide whether a job fits), `planning`, `structure`
and `review_gate_default`. Offerings are created and changed only through these tools (`/offerings`); the generic
campaign tools refuse the offering fields. A duplicate key returns 409, an invalid profile or a changed key 422, and
an unknown key 404. There is no delete: retire an offering with `is_active=false`.

Bind a proposal to an offering with `offering_key` on `create_proposal` or `update_proposal`. A write on a bound
proposal (`write_proposal_from_input` with `input_text`) then runs the offering's planning chain first: it generates
the planning documents, records an agent review of each, and for the `story_points` methodology creates an engine
run from the Jira plan, adopts it and sets the offer. The chain never blocks the write and is skipped when the owner
has already planned the proposal. `review_gate=true` (or the offering's `review_gate_default`) stops the chain after
the drafts are generated, so a person reviews them.

Commercial templates (templated offerings): `list_offering_templates`, `get_offering_template`, `list_sample_offerings`, `list_offering_blueprints`, `get_offering_blueprint`, `import_sample_offering`, `clone_offering`, `get_offering_commercial`, `update_offering_commercial`, `validate_offering`, `list_offering_versions`, `get_offering_version`, `get_offering_discovery_requirements`, `calculate_offering_price`, `simulate_offering_margin`, `list_labor_roles`, `list_catalog_cost_versions`. A templated offering is an offering with a commercial template (`managed_services` or `software_development`); the "engine offer" is unrelated. A template works for an organization only after an owner enabled it (409 until then). An import is an inactive draft with no prices; a clone is an inactive draft that copies the source's configuration, item prices and billing rate; A blueprint is a saved starting point for a templated offering: an offering's structure with every price, cost and supplier term removed, private to the organization that saved it or shared with every organization. `list_offering_blueprints` returns the organization's own and the shared ones (`mine` tells them apart) and `get_offering_blueprint` one with its content; `import_sample_offering` takes exactly one of `sample_key` or `blueprint_id`, and a blueprint import is the same inactive draft with no prices (an archived blueprint is refused, 409). Saving, renaming, sharing and archiving a blueprint are owner actions and have no tool. `import_key` makes an import repeatable and `expected_revision` guards an edit (409 when stale). A refused write says in its text what to fix: the config fields, the catalog items to map, or the current revision. Price and margin calls save nothing and take `choices` (Software Development: `engagement_kind`, `tier`, `billing`; Managed Services refuses any); pass an unknown quantity as `{"value": null, "source": "unknown"}`, never as zero. Publishing, archiving, template activation, cost versions and labor-role changes are owner actions through the Proposer API and have no tool. With `OFFER_TEMPLATES_ENABLED` off every tool answers 404 "Offer templates are not enabled.".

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
   Check `owner_needed` in the status, or read `get_review_report`, for findings that need a decision. With the
   owner's answers, call `answer_review_cluster` per claim and `apply_review_answers` once, then poll
   `get_review_status` until `answers.last_pass.status` is final.
8. `generate_document(proposal_id, format="docx")` and share via `get_document_download_url`.
   It returns 409 while the automatic review or an owner-answer pass is in progress; the review verdict never blocks
   export. Every export is checked: a blocked export lists its findings, and `check_document` is the dry run.

## Run directly (debugging)

```bash
PROPOSER_API_BASE=http://localhost:8000/api/v1 proposer-mcp
```

It speaks MCP over stdio, so it will appear to "hang" waiting for a client — that's expected.
