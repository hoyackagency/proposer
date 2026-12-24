# Hoyack Proposer

Northstar FE is the front door for signed-in commercial use. Owners manage
catalog, offerings, campaigns, contracts and agent settings for their
organization. Members can run entitled commercial proposal workflows.

### Membership-private Updraft drafts

In the shared database, apply Spine `membership_access_v1` before Proposer
revision `0024`. Then apply Spine's `scripts/harness_worker.sql`,
`scripts/credential_broker.sql`, `scripts/harness_runtime.sql`, and
`scripts/proposer_runtime.sql`. Create the membership-bound key from the backend
with `python -m scripts.api_key create --organization ORG_UUID --membership MEMBERSHIP_UUID --name updraft --key-file PRIVATE_DIR/proposer_api_key`.
The key
can create or update its membership's Updraft clients and drafts.

Private drafting requires both app entitlements, a verified personal Ollama
key and an allocated Hermes harness. The worker runs the existing text writer's
steps in the membership's offline container. Independent reviewer families,
layout generation and cover generation are disabled for private drafts. Check
Spine's proxy and turn-worker journals if writes stall. Check source ownership
before importing any historical draft.

New artifacts use `documents/organizations/<org>/<proposal>/` for team work
and `documents/organizations/<org>/memberships/<membership>/<proposal>/` for
private work. The app checks the owning proposal before retrieving an artifact.

Proposer writes Hoyack client proposals. It turns discovery material (an interview, pasted notes, a Fireflies
meeting or a transcribed recording) into a priced, structured draft, has the draft attacked once by a 16-reviewer
adversarial panel, lets the writer make one master revision, and exports the result as DOCX, PDF or Markdown with an
optional Master Services Agreement. An MCP server exposes the same workflow over Streamable HTTP or stdio to AI agents, including the Hermes
`ceo` profile.

Last checked against the code on 2026-11-11 (main `7ae09db`, Alembic revision 0016); the Sales-Funnel-Hub handoffs add
0017 and 0018, quote lines add 0019, and sign-in adds 0020 and 0021 (2026-11-16).

## REST and MCP integration contract

Verified November 22, 2026. The app REST API is Proposer's business interface;
`mcp-server/` adapts it for agent tool discovery/calls. Updraft's production bridge
calls REST directly and does not require a Proposer MCP connection. Hermes CEO and
other configured MCP consumers can use the separate MCP server. Mercury's Updraft
desk CLI is a different interface, not a Proposer or Updraft MCP server.

For cross-app consistency, the recommended pattern is authenticated versioned REST
for app operations and thin app-owned MCP adapters over Streamable HTTP where agents
need MCP tools. Keep stdio available for existing local consumers; do not treat it
as a different business API. Standardize negotiated protocol compatibility, tool
schemas/errors, authorization, credential delivery and contract tests rather than
blindly forcing upstream services and all clients onto the same SDK release.

The current Proposer HTTP MCP endpoint requires authentication. Its service token
and backend API credential are distinct; configured caller API keys are also supported.
Preserve the existing per-request identity behavior and never expose backend credentials
to browser clients. [MCP deployment details](mcp-server/README.md) describe setup.
Updraft includes its own optional MCP adapter for reads and calls Proposer REST for drafts. See the [Updraft operator guide](https://github.com/hoyackagency/updraft/blob/main/docs/OPERATOR-INTERFACES.md) for profile credentials, setup, health checks and rollback.

## Architecture

| Piece | What it is |
|---|---|
| `backend/` | FastAPI + SQLModel on Python 3.12. Every model call goes through the Hermes gateway (`hermes_client`, `llm_roles`, `llm_tasks`). PDF export shells out to headless Chromium. |
| `frontend/` | React 18 + TypeScript + Chakra UI + TanStack Query + React Router, served by the Vite dev server on port 5175, which proxies `/api` to the backend. Pages: dashboard, proposals and the proposal workspace, clients, campaigns, contracts, agents, settings, company profile. |
| `db` | Postgres 16 in Docker, named volume `postgres_data`. This is the live data; the `proposer.db` SQLite files in the repo are local leftovers. |
| Workers | Daemon threads started in the FastAPI lifespan (`backend/app/main.py`) over database queues: the write worker, the adversarial review worker, the layout worker, the visuals worker and, when Conch is on, the Conch inbox worker. There is no Redis or Celery. |
| `mcp-server/` | MCP server with 140 tools, a thin adapter over the REST API. The desktop deployment uses Streamable HTTP at `http://localhost:8810/mcp`; stdio is also supported. |
| Hermes gateway | On the host (`127.0.0.1:8642`). It is the only path to a language model. It serves Proposer's 26 profiles, declared in `hermes/profiles.yaml`: eight specialists (`proposal-writer` among them), `art-director`, `cover-judge` and the 16 reviewers. |

Alembic owns the Postgres schema (`backend/alembic/`). On startup `init_db()` (`backend/app/core/db.py`) upgrades
Postgres to the newest revision in process, in one transaction, and logs one `db.migrate` line; against a database
already at head it changes nothing. The baseline revision recognises a database from before Alembic and adopts it, so
nothing is ever stamped by hand. SQLite (the unit tests, a host dev server) is built with
`SQLModel.metadata.create_all` instead and never runs Alembic. Either way `init_db()` then seeds the default
campaigns, agent configs and company profile. To change the schema, change the models, run
`alembic -c backend/alembic.ini revision --autogenerate -m "..."` from the repository root with `DATABASE_URL`
naming a Postgres at head, and read the revision it writes before committing it.

API routes live under `/api/v1` (`backend/app/api/routes/`); `GET /health` returns `{"status": "ok"}`. Sign-in is
optional and off unless `SUPABASE_URL` is set ([Sign-in](#sign-in)): without it the app has no login, so protect it
with the deployment's access boundary.

## Sales-Funnel-Hub integration

`POST /api/v1/integrations/sales-funnel-hub/handoffs` accepts a submitted discovery brief from
Sales-Funnel-Hub. For managed handoffs, deliver the same `SALES_PROPOSER_MASTER_KEY`
to both services from Infisical. Proposer derives a signing key for each organization
using HMAC-SHA256 over `sfh-proposer:v1:<canonical organization UUID>` and requires
that organization to have both Sales and Proposer enabled. Explicit organization
signers retain their existing grants. Keep the write worker enabled.

The request is authenticated by `X-Sales-Funnel-Organization-Id`, `X-Sales-Funnel-Timestamp` and
`X-Sales-Funnel-Signature`. The HMAC-SHA256 input is
`v1\n<timestamp>\n<METHOD>\n<exact path and query>\n<organization UUID>\n<idempotency key>\n<body>`;
GET has an empty key and body. This prevents replay across POST, status, document and redirected paths.
Requests are limited to five minutes old and POST bodies to 300 kB. Proposer also checks the brief's
`contentHash`; `Idempotency-Key` must be 1–255 visible ASCII characters and is authenticated before any
write. A valid handoff creates or reuses the intake's client,
creates a proposal, and queues the ordinary `write_from_input` background writer. The 202 response names
the handoff, proposal, job and status path. Retrying the identical body and idempotency key returns the
original receipt without another proposal; reusing a key for a different brief is a 409.

Sales-Funnel-Hub polls `GET /integrations/sales-funnel-hub/handoffs/{id}` with that method/path-bound
signature. The response stays `generating` while the write or its export review is active, becomes
`ready` with Markdown, preview HTML and the live generated-document manifest, or becomes `failed` with a
prospect-safe message. The first ready read creates the normal Markdown export if none exists. Generated
proposals and associated files, including contract exports, are downloaded through
`GET .../handoffs/{id}/documents/{document_id}`, signed for that exact document path. These integration routes
never expose the writer's internal error or accept a proposal id that belongs to another handoff.

## Proposal templates

- **Default (Hoyack consultative).** Overview and objectives, issues you face, solutions that define
  success, scope limitations (can be hidden per proposal), pricing and an executive summary with
  signature, followed by the MSA. Seeded campaign: *AI Automation*.
- **Planning and audit engagements.** Pass `engagement_kind` = `greenfield`, `brownfield` or `audit`
  (tier `poc`, `sprint` or `program`, optional; `planning_scope_override` replaces the sized scope) to write a
  fixed-price planning proposal. The model only sizes the scope; `services/pricing/planning.py` prices it from the
  planning catalog. The draft carries a `planning_table` and never prices implementation. `planning_billing:
  "actual_hours"` on the write request bills the raw hours rounded up, with no tier floor; the default is the
  catalog tier. A planning price guard sets `needs_review` when a dollar figure other than the fee, the 20% deposit
  and the balance appears.
- **Gov.** A proposal-level document profile (`proposal_template: "gov"`), independent of campaign. It has fixed
  sections, among them a requirements traceability matrix, technical approach, staffing, schedule and acceptance,
  quality and risk, past performance and an engine-filled price/cost section, plus linked review items. Optional bid
  context holds requirements, evaluation factors and experience. The writer makes one outline call and then writes
  the sections in parallel (`GOV_SECTION_WORKERS`). The MSA is omitted unless `gov_attach_msa` is set. A draft with
  `[Input needed: ...]` placeholders prints a "DRAFT" cover line and exports only with `force` (see "Documents and
  contracts"). See [docs/gov-proposal-template-spec.md](docs/gov-proposal-template-spec.md) and
  [docs/gov-template-validation.md](docs/gov-template-validation.md).

**Upwork bids.** A proposal marked `upwork_safe` exports without Hoyack or client contact details and with payment
terms Upwork allows: time and materials becomes hourly billing through Upwork (weekly, no advance, no escrow), any
other method becomes escrow, and explicit Upwork terms are kept. The write request's `short_upwork_summary` shortens
only the executive summary to a few sentences with no price; a dollar amount in it sets `needs_review`. `short_bid`
shortens the whole bid, and applies on its own at a budget at or below the organization's short-bid cutoff
(Settings → Proposals → Commercial; 10,000 at first). Bids are written in the first person.
`letter_structure` and `style_exemplars` on the write request shape that summary's structure and tone.

Every draft is an `AgentRun` (`proposal_writer`). Edits and section regenerations save new runs, so
history is kept. `POST /api/v1/imports/scan-proposal` reads a normalized proposal and reports what it found; it
writes nothing.

Charts, the Engagement at a Glance page and cover art are on by default per proposal (`include_charts`,
`include_glance`, `include_visuals`). Charts are drawn from the pricing model or the adopted engine offer and need
supported source data. Advisory offers with a block pricing table (Proposal scope, Hourly rate, Hours per block,
Block 1 fee) show the shared hour allowance and its arithmetic value at the stated rate, rather than a delivery
timeline or invoice forecast. These block exports preserve the approved narrative instead of inserting
layout-generated prose. Inconsistent block prices are not charted. Cover art and the layout pass are described under
"Documents and contracts".

## Campaigns and offerings

A campaign is a reusable blueprint: voice and tone, win themes, target client, default deliverables and
exclusions, a default pricing table and method, and the variant (`hoyack_consultative`). Attach one or more campaigns to every proposal. The variant `thunderstaff_subscription` was retired on 2026-12-05: it cannot be set, and a proposal still attached to a campaign that has it is refused until the campaign is detached. A synchronous write answers 422; a background write ends as a failed job with the same text. Planning requests and Gov narrative-section regeneration stay allowed.

An **offering** is a line of business: a campaign of kind `offering` with a validated profile. The profile holds a
`key`, `match_criteria` (what a caller such as Updraft reads to decide whether a job fits), `planning` (which
planning documents to generate, the bidding methodology and the block-hour cap), an optional letter `structure`, and
`review_gate_default`.

- Routes: `GET /offerings` (active only; `?include_inactive=true` for all), `GET /offerings/{key}`,
  `POST /offerings` (409 on a duplicate key) and `PATCH /offerings/{key}`. There is no delete; retire an offering
  with `is_active: false`. The generic campaign routes refuse the offering fields.
- Bind a proposal with `offering_key` on proposal create or update (422 for an unknown or inactive key). The
  offering becomes the proposal's first campaign, and its planning settings fill only the fields the caller left at
  their defaults.
- **Unattended planning chain.** A background `write-from-input` with `input_text` on an offering-bound proposal
  first generates the offering's planning documents, records an agent review of each (which makes it a proposal
  source), and, for the `story_points` methodology, creates an engine run from the Jira plan, adopts it and sets the
  offer. It is bounded by `OFFERING_PLANNING_BUDGET_SECONDS`, never blocks the write, and is skipped when the owner
  has already planned the proposal. The result is stored on the writer run (`input_json.planning_chain`).
  Each document's reply is repaired where the fix is unambiguous (duplicate acceptance ids, a key declared twice,
  derived Jira block totals and dependencies) and otherwise sent back to the model, at most twice, with every problem
  named. For `story_points` the chain also dry-runs the engine on the Jira plan before storing it, so a stored plan is
  one the engine prices (catalog coverage keys, one owning block per requirement, the block-hour cap); a `ux`,
  `openapi` or `database` document that stays invalid is skipped and listed in `planning_chain.skipped_documents`,
  and any other failed kind stops the chain with its reason. The manual planning route makes no dry run: it stores
  the reply as an editable draft.
  For `story_points` every generation route (this chain and the manual one) also states `PLANNING_HOURS_PER_STORY_POINT`
  as the owner's rate and sets it on every task before block totals are derived; stored or hand-edited plans, and
  other methodologies, are untouched.
- **Review gate.** With the gate on (`review_gate` on the proposal, else the offering's default) the chain stops
  after generating the drafts, so a person reviews them; the bid is still written from the notes.
- Seed the six Hoyack offerings (`greenfield`, `orphan_adoption`, `managed_devops`, `ai_governance`,
  `ai_augmented_development`, `data_pipelines`) through the API with
  `python -m scripts.seed_offerings --api-base http://localhost:8000/api/v1 --live`, run from `backend/`. It upserts
  by key and refuses port 8000 without `--live`. The source is `backend/app/data/hoyack_offerings.json`.
- There is no offerings screen in the web UI yet; use the API or the MCP tools.

## Discovery

- **Interview:** `POST /proposals/{id}/interview/start`, `/answer`, `GET /status`.
- **About the kind of work:** `GET /proposals/{id}/interview/trade` lists the questions and quantities for the proposal's
  kind of work, and `PUT .../trade/{key}` saves one answer in place of the one before (409 while a review runs). They are not
  counted with the interview. `GET /industries` lists the nine kinds of work with example services that open in the service
  form. The content is `backend/app/data/industry_profiles.yaml`, checked at startup; a proposal made before its
  `applies_from` day gets no questions.
- **Pasted notes or a transcript:** `POST /proposals/{id}/agents/write-from-input` takes raw input, plus
  optional owner `adversarial_constraints` and pricing options, and writes the draft in one
  call. `/transcripts` stores and analyzes transcripts. `/imports/extract-text` reads `.docx` and
  plain-text uploads.
- **Fireflies:** `/integrations/fireflies/meetings` and `/import` pull a recorded meeting into a proposal.
  This needs `FIREFLIES_API_KEY`.
- **Enrichment:** `/agents/cross-examine` and `/agents/pain-chain`.

## Conch recordings

Meeting recordings can be transcribed by the separate Conch service and used as proposal sources. The feature is
off by default (`CONCH_ENABLED=false`); with it off or Conch unreachable, every other workflow is unchanged.

1. **Upload held:** `POST /proposals/{id}/recordings` relays the audio to Conch as a held job. Nothing is transcribed.
2. **Explicit start:** `POST /proposals/{id}/recordings/{submission_id}/start` with `{"attempt": N, "approved": true}`
   is the only thing that ever runs transcription. Upload, refresh, callbacks, retries and reconciliation only read.
3. **Signed callback:** Conch posts `transcript.ready` to `/api/v1/integrations/conch/events` (HMAC-SHA256 over
   timestamp and body with `CONCH_CALLBACK_SECRET`); the receiver only stores the event.
4. **Import:** the inbox worker fetches the full pinned transcript and adds it as an unselected, unreviewed source.
5. **Review and include:** mark the source reviewed and selected (`PATCH /proposals/{id}/sources/{source_id}`),
   alongside notes and documents.
6. **Preview and generate:** `GET /proposals/{id}/definition` previews the composed input,
   `POST /proposals/{id}/definition/snapshots` freezes it, and `write-from-input` with `definition_snapshot_id`
   (instead of `input_text`) writes from that snapshot. The transcript is never truncated.

Settings: `CONCH_ENABLED`, `CONCH_BASE_URL`, `CONCH_API_TOKEN`, `CONCH_CALLBACK_SECRET`, `CONCH_CALLBACK_TARGET`,
`CONCH_SERVICE_ID`, `CONCH_INBOX_WORKER_ENABLED` (off by default; turn it on to import transcripts),
`CONCH_MAX_UPLOAD_SIZE_MB` and `CONCH_SPOOL_DIR`. The MCP tool `write_proposal_from_input` accepts
`definition_snapshot_id` as the alternative to `input_text`.

## Planning documents

A proposal can carry optional, versioned planning documents, written from a frozen definition snapshot. The ten
kinds, in catalog order: `lean_canvas`, `brd`, `frd`, `nfr`, `ux`, `backend`, `openapi`, `database`, `jira_plan` and
`jira_register` (derived from the plan, never edited directly).

- **Settings** (`PUT /proposals/{id}/planning-documents/settings`): `document_profile` (a planning
  template key, listed by `GET /planning-templates`), the kinds to write, `bidding_methodology` (`sfp`, `story_points`,
  `bottom_up` or `mixed`) and `max_block_hours`. A profile's defaults apply only with `apply_profile=true`.
- **Generate** (`POST .../planning-documents/generate`): needs a `definition_snapshot_id` and runs as a background
  job by default (202 with a write job; poll `GET /proposals/{id}/agents/write-jobs/{job_id}`). One model call per
  kind; a failure keeps the drafts that succeeded.
- **Review and include.** Each result is a `draft` version. `POST .../{document_id}/review` marks the current version
  reviewed and creates a proposal source; only a reviewed version can be selected
  (`POST .../{document_id}/selection`). An edit (`PUT .../{document_id}`) saves the next version as a draft and
  archives the document's earlier sources. Old versions and old definition snapshots are kept.
- **Download** (`GET .../{document_id}/download?format=`): Markdown and JSON for every kind, plus OpenAPI YAML, the
  database ERD as SVG and Jira CSV for the two Jira kinds.
- **Price from the plan.** `POST .../{document_id}/versions/{version_id}/engine-run` creates an engine run from a
  reviewed `jira_plan` under the `story_points` methodology.

The workspace panel is `frontend/src/PlanningDocuments.tsx`. Design notes: `docs/planning-document-suite-spec.md`
(local, not committed).

## Pricing

- **Per-proposal calculators** (`/proposals/{id}/pricing/...`): time and materials, labor value,
  planning, and value pricing (lost opportunity, revenue enablement, risk reduction, strategic data
  value). Pricing methods: `auto`, `t_and_m`, `fixed_price`, `value_pricing`, `subscription`, `license`.
- **Default drafts:** a pricing model call produces a cost model (hours, billing rate, budget,
  milestones, weekly burn), which is saved as a `PricingModel` with the organization's payment terms.
- **Commercial defaults are organization settings** (Settings → Proposals → Commercial): the default billing rate,
  support percent, payment terms per pricing method, weekly and maximum pace, the short-bid cutoff and the quote
  terms. A client without a rate uses the organization default; if neither is set, the write is refused with a
  message naming the setting. The agent-config keys `default_weekly_hours` and `short_bid_budget_max` were read
  once, when the setting was created, and are not read again.
- **Planning and audit:** `GET /api/v1/pricing/planning/catalog` and `POST /api/v1/pricing/planning/quote`
  price a scope without a proposal, at the catalog tier. The `PLANNING_*` settings tune the catalog.
- **Estimation and sliding-rate engines.** An engine run estimates and prices a scope with no model call. The
  estimation engine (`backend/app/estimation/`: constants registry, Simple Function Point sizing, repeatability gate,
  delivery rate, uncertainty cone, milestones, AI activities, work packages, risk simulation, compute budgets,
  calculation trace) feeds the sliding capacity-rate pricing engine
  (`backend/app/services/pricing/sliding_rate.py` with `plan/v1_4.yaml`), which prices a capacity menu of rows named
  `R{resources}@{pace}`. A run can also be priced from story points and delivery blocks. A run is immutable; it
  stores its inputs, outputs, versions and hashes.
  - **Approved rate.** When the proposal carries `billing_rate_override`, the run is priced at exactly that rate:
    each milestone is its hours times the rate, with no rate floor, sliding premium, premium tier, minimum fee or
    Upwork fee on top, so every row costs the same and rows differ by schedule only (the recommended row is the
    smallest team at its fastest pace). The writer run then stores that fee table as `pricing_model`. Changing or
    removing the rate afterwards makes the offer stale. Without an approved rate nothing changes.
  - Routes: `POST` and `GET /proposals/{id}/engine-runs`, `GET .../engine-runs/{run_id}`,
    `POST .../engine-runs/{run_id}/adopt`, `GET .../engine-runs/{run_id}/client-view` (client-safe numbers only) and
    `PUT`, `GET`, `DELETE /proposals/{id}/engine-offer`.
  - To reach a proposal, a complete run is adopted and one priced row is set as the offer. A row marked not
    selectable needs an owner `exception_reason`. Adopt and offer changes return 409 while an automatic review runs.
  - In the workspace the Engine runs panel (`frontend/src/EngineRuns.tsx` and the `Engine*.tsx` panels beside it)
    lists runs, adopts, sets the offer and shows calculations, coverage, checks and scenarios. Creating a run,
    baselines and recording checks are API and MCP only.
- **Defensible estimation.** Evidence around an engine run:
  - *Baselines* (`/proposals/{id}/estimate-baselines`): a requirements baseline moves working, reviewed, frozen,
    superseded. A run binds to a frozen baseline with `inputs.baseline_id`.
  - *Trace, verify, replay:* `GET .../engine-runs/{run_id}/calculations` reads the calculation trace,
    `GET .../verify` checks the stored hashes, and `POST .../replay` re-runs the engines over the archived inputs
    and constants and writes nothing. `GET /proposals/{id}/estimate-audit` is the append-only audit trail.
  - *Findings* (`GET .../engine-runs/{run_id}/findings`): severity `block`, `warn` or `info`. Only a block refuses an
    offer.
  - *Independent checks* (`.../engine-runs/{run_id}/checks`, `.../estimate-checks/{check_id}/reconcile`): a
    separately authored estimate compared with the run's P50. A divergence above 15% shows as a warning finding
    until it is reconciled.
  - *Comparisons* (`/proposals/{id}/estimate-comparisons`): immutable sensitivity scenarios against a base run,
    with separate effort, schedule, internal-cost and selling-price deltas. A scenario run can never be adopted or
    offered.
  - *Phase 3 inputs* on a run: `ai`, `risk_model` (Monte Carlo), `compute` and `quote_policy` (percentile 50, 70 or
    80; default 70). Catalogs: `GET /api/v1/estimation/ai-assumptions` and `/estimation/compute-prices`. The compute
    catalog ships empty, which means no reviewed prices, not zero cost.
  - Labor and delivery cost, margin, markup, compute prices and cost deltas are internal. Only the client view is
    safe to show a client.
- **Sandbox stack:** `scripts/sandbox.sh up|down|status|logs` runs a second compose project, `proposer-est`,
  from the current checkout (or worktree) so estimation work never touches the live stack: backend
  `localhost:8100`, frontend `localhost:5275`, Postgres `localhost:5433`, own volume
  `proposer-est_postgres_data`. It uses `docker-compose.sandbox.yml` over `docker-compose.yml`, points Hermes at an
  unreachable host, turns attestation off and mounts no `.env`. `down` keeps the data; `down --wipe` drops it. The
  scripted walk-throughs `backend/scripts/sandbox_smoke.py`, `sandbox_full_scope.py`, `sandbox_phase3.py` and
  `sandbox_planning_documents.py` run against it and refuse port 8000.

## Quote lines and catalog

A quote line is one priced thing sold with a standard proposal: a recurring service, a one-time fee, a physical or
digital good, a license or a usage item. Lines are stored apart from the draft (`quote_line`, with the proposal's
`quote_terms_json`), so the writer never rewrites them. Editing quote lines never starts another review; while the
automatic review is running, line and terms changes are refused (409), so wait until the review is terminal. Each line
carries its own name, price, quantity, billing, optional flag and a required `scope_ref` (the scope statement it
covers); `unit_cost` is internal. Hour-based pricing is unchanged: it stays in the draft and is projected at read time
as read-only labor lines in the quote, whose totals are one-time, monthly and annual recurring, first year and
contract value.

- **Catalog.** `catalog_item` is the reusable sellable item (SKU, name, kind, unit, billing, price, optional cost,
  taxable, default term). Adding a line from an item snapshots its name and price; a later price change or deleting
  the item leaves the line as it was (`item_id` becomes null).
- **Offering items.** An offering maps catalog items with a default quantity, so `apply-offering` fills a proposal's
  quote from its campaign's offering.
- **Terms.** Contract term (1 to 120 months), `renew` or not, and a deposit basis: `labor_only` (the existing
  advance on labor), `one_time_percent`, `contract_value_percent` or `recurring_periods` (the first month, quarter,
  half or year of recurring services, set by `deposit_period`). An advance of 0 prints no due-at-signing row.
- **Frozen versions.** `POST .../quote/versions` stores an immutable copy with a content hash; marking a proposal sent or accepted
  freezes the quote, and a failed freeze is a 409 when the proposal has lines.
- **Routes.** `/catalog/items` (`GET`, `POST`, `GET`, `PATCH`, `DELETE` by id); `/offerings/{key}/items` (`GET`,
  `PUT`, `DELETE .../{item_id}`); `/proposals/{id}/quote` (`GET`), `.../quote/lines` (`POST`, `PATCH` and `DELETE` by
  line id, `PUT .../lines/order`), `.../quote/terms` (`PUT`), `.../quote/apply-offering` (`POST`) and
  `.../quote/versions` (`GET`, `POST`, `GET .../{number}`). Write routes return 409 on a Gov proposal, and line,
  order, terms and apply-offering writes return 409 while the automatic review is in progress (freezing stays allowed).
- **MCP tools (15).** `list_catalog_items`, `create_catalog_item`, `update_catalog_item`, `delete_catalog_item`,
  `list_offering_items`, `set_offering_item`, `remove_offering_item`, `get_quote`, `add_quote_line`,
  `update_quote_line`, `delete_quote_line`, `set_quote_terms`, `apply_offering_items`, `freeze_quote`,
  `list_quote_versions`.
- **UI.** The Catalog page (`frontend/src/CatalogPage.tsx`, nav link "Catalog"), and the Quote Lines panel in the
  proposal workspace settings (`QuotePanel.tsx`) with the offering's item list on the Campaigns page.
- **Migration** `0019` adds `catalog_item`, `offering_item`, `quote_line`, `quote_version` and `proposal.quote_terms_json`;
  its downgrade drops them.
- **Never client-facing:** `unit_cost` and any margin stay out of the Markdown, DOCX, PDF, SOW, writer prompt and
  review packet. Standard proposals only.
- **Nothing changes for an existing proposal until a line is added.** With no stored lines and no quote terms the
  rendered Markdown, DOCX, PDF text, writer prompt and review packet are the same as before.

Golden regression: `backend/scripts/golden_regression.py` proves that last point on real proposals. It is read-only
(no migration, commit or export) and imports no quote code, so one copy runs under the old and the new code. From
`backend/`, against the same database:

```bash
python -m scripts.golden_regression snapshot DIR --ids id1,id2        # or --ids-file ids.txt (one id per line, # comments)
python -m scripts.golden_regression compare DIR                        # exit 0 same, 1 differs (unified diff), 2 bad id
```

Run `snapshot` with the code before the change and `compare` with the code after it. It compares the Markdown
`_render_markdown` produces from the bound draft and `totals.json` (the pricing model's `total_budget` and milestone
`estimate`s), ignoring only the "Prepared <date>" line. The export-only post-processing (chart image links and visual
placement lines) is not compared.

## Commercial templates

A commercial template is a priced structure an offering can follow. Two are registered: `managed_services` and
`software_development` (samples `greenfield_development`, `brownfield_development` and `orphan_adoption`; its quote previews take `choices` `engagement_kind`,
`tier` and `billing`). `consulting` is named for a later plan and is not registered. A templated offering is an existing offering (a
`campaign` row of kind `offering`, addressed by `offering_key`) plus one `offering_commercial` row that holds its
commercial configuration. Offerings without that row are legacy offerings and behave exactly as before. In this
repository "offer" alone means the engine offer (`proposal.engine_offer_json`); code, routes and tools say
**offering**, and the new concept is a **commercial template** (`commercial_template`, route segment
`offering-templates`), never `template_key`, which is the draft document template.

The reference documents are [the specification](docs/offer-template-system-spec.md) (the owner's text, saved as it was
written) and [the design record](docs/offer-template-system-design-record.md). The record, section 9 first, wins over
the specification, which it names by its original file name, `2026-12-05-proposer-offer-template-system-spec.md`,
wherever the two differ.

Everything is behind `OFFER_TEMPLATES_ENABLED` (default `false`): with it off every route and tool below answers
404 `{"detail": "Offer templates are not enabled.", "code": "offer_templates_disabled"}`. A request without credentials
still gets 401 first.

**Routes** (all under `/api/v1`; the role is the least role that may call it):

| Method and path | Role | Purpose |
|---|---|---|
| `GET /offering-templates`, `GET /offering-templates/{commercial_template}` | viewer | The library (name, version, sample keys, `enabled` for this organization) and one template with its `configuration_schema` |
| `PUT /offering-templates/{commercial_template}/activation` | owner | `{enabled}` |
| `GET /offering-templates/{commercial_template}/samples` | viewer | The sample offerings |
| `GET /offering-blueprints`, `GET /offering-blueprints/{blueprint_id}` | viewer | Saved blueprints: the list (no content; `?include_archived=`, `?commercial_template=`) and one with its `content` (see Blueprints) |
| `POST /offering-blueprints`, `PATCH /offering-blueprints/{blueprint_id}` | owner | Save a blueprint from an offering; rename, describe, share, archive or restore one |
| `POST /offerings/import-sample` | member | `{sample_key or blueprint_id, offering_key, name?, import_key, catalog_mapping?, dry_run?}`: 201 with the new draft, 200 when `import_key` was already imported, 200 with a preview for `dry_run` |
| `POST /offerings/{key}/clone` | member | `{offering_key, name}` |
| `GET /offerings/{key}/commercial` | member | The working configuration, status, `revision` and `has_unpublished_changes` |
| `POST /offerings/{key}/commercial` | owner | `{commercial_template}`: attach a pricing model to an existing, inactive offering (201) |
| `PUT /offerings/{key}/commercial` | member | `{config, expected_revision}`; 409 `stale_revision` when the revision moved |
| `POST /offerings/{key}/commercial/validate` | member | `{"issues": [...], "ok": bool}` (200) |
| `GET /offerings/{key}/versions`, `GET /offerings/{key}/versions/{number}` | viewer | Published versions |
| `POST /offerings/{key}/versions` | owner | Publish |
| `POST /offerings/{key}/archive` | owner | Archive |
| `GET /offerings/{key}/discovery-schema` | viewer | The quantities a quote needs; `?version=` (integer) and a repeated `?selected=` (optional component keys) |
| `POST /offerings/{key}/quote-preview` | member | A quote from `QuoteRequest` fields plus `version`; never writes |
| `POST /offerings/{key}/simulate` | member role and sees internal pricing: an owner, a member-role organization-wide machine key, or anyone with sign-in off | The same fields plus `scenarios` (at most 20); 403 `internal_pricing_required` otherwise |
| `GET`, `POST /catalog/items/{item_id}/cost-versions` | viewer (costs shown only to those who see internal pricing), owner | Cost versions |
| `GET`, `POST`, `PATCH /labor-roles`, `/labor-roles/{role_id}` | viewer (costs shown only to those who see internal pricing), owner | Labor roles |

**Roles.** A viewer reads the library, the discovery schema and published versions; in a version a viewer reads,
`content.config` is null, and the version `content_hash` a viewer receives is the hash of that content, not of the
stored version. A member, and an organization-wide machine key with the member role, imports, clones, edits a draft's
configuration, validates and previews; a key bound to a membership (Updraft's kind) may make none of these writes (403).
Internal economics follow `sees_internal_pricing`: an owner, any organization-wide machine key (a viewer-role one
included, which reads unit costs through the labor-role and cost-version GETs), a key bound to an owner's membership,
and any caller when sign-in is off see them. A signed-in member sees the customer projection of a quote: lines, amounts
and totals, and no cost, margin, workload cost or cost snapshot. The MCP server acts as the caller's Proposer key when
one is presented, so that key's role and pricing access apply (a membership-bound or viewer-role key gets 403 on the six
write tools); with the MCP token it acts as its own key, `PROPOSER_API_KEY`. Owner decision, 2026-12-06: members who can
configure pricing may infer cost-version and labor-role costs, through draft previews and through the markups and
margins of published configurations; the cost-version and labor-role routes still hide the raw figures from members.
Publishing, archiving, activation and cost entry are owner calls to the API until Plan 2 ships screens; no MCP tool does
any of them.

**Activation.** An organization with no `offering_template_activation` row has the template disabled, and only an
owner enables it; two first activations at once resolve last writer wins. Import, clone, publish and preview all need
the template enabled for the organization (409 otherwise).

**Lifecycle.** An offering is `draft`, `published` or `archived`. Archive is terminal, and an archived offering cannot
be cloned, edited, published or quoted. Publishing needs a configuration with no `error` issues, sets `is_active` and
snapshots an immutable `offering_version` (canonical JSON with a content hash); publishing unchanged content returns the
latest version (a concurrent publish is settled by the unique version number). Editing a published offering changes only
the working copy. `PATCH /offerings/{key}` and `PATCH /campaigns/{campaign_id}` answer 409 `offering_not_published` when
they would set `is_active` true on a templated offering that is not published, whatever the setting. A campaign that has
a commercial row or a published version cannot be deleted (409).

**Costs.** `catalog_cost_version` rows are append-only costs of a catalog item with `effective_from` and optional
`effective_to`; `labor_role` holds an hourly cost (or an annual loaded cost, paid hours and utilization from which it is
derived). A quote resolves each cost reference as of `as_of`, which can never be after today (422 `as_of_in_future`):
the cost version in force, else the catalog item's own `unit_cost` (flagged not replayable, because that column is
mutable), else missing. A labor role costs under `role:<key>`, a prefix no component key or allocation key may start
with, and the component key `package` is reserved for the package line. An inactive or missing labor role, and a catalog
item that was deleted or cannot be read, resolve to a null cost and never raise. Replay is exact only for entries marked
replayable: labor role costs have no versions, and a cost version entered later with an earlier `effective_from` changes
an earlier replay (Plan 5 stores the cost snapshot with the quote). Cost resolution runs up to two queries per cost
reference (a catalog item and its cost version; a labor role takes one); it needs batching before the backend is pointed
at a remote pooled database.

**Managed Services.** The template covers drivers (users, endpoints, servers, sites), priced components, labor
activities, a package price and policies (margin floor, missing and stale costs, commitment exposure, maximum discount,
rounding). A configuration holds at most 500 components, 2000 activities and 5000 dependency edges, and a term of at
most 600 months. A quote is a pure function of the request, the configuration and the resolved costs, so the same three
give the same `content_hash`. That is the hash of the full result, which only a caller who sees internal pricing
receives. Any other caller that may preview (a signed-in member) receives the customer projection, and its
`content_hash` is the hash of that projection, of what the caller receives, so it differs from the internal hash of the
same quote; the same holds for a viewer's version `content_hash` (see Roles). This deviates from the design record (5.3
and 9.4 call the quote `content_hash` the hash of the result): a hash of the full result would let a caller who knows
the prices and picks the quantities test a guessed unit cost offline. When a margin floor is set and a discount is asked
for but the blended margin cannot be worked out (a cost is missing), the quote carries an `approval_required` issue
`margin_unverifiable`. Two samples ship, `managed_it` and `managed_devops`; importing one creates an inactive draft with
no prices and catalog items at price 0 under `SAMPLE-...` SKUs (a second import reports the existing items as a conflict
to map).

**Blueprints.** An offering blueprint (`offering_blueprint`, route segment `offering-blueprints`, field
`blueprint_id`; the app calls it a template) is a saved starting point for a templated offering: an organization
captures one from any of its templated offerings, from the working copy or from a published version, and it holds the
offering text (name, description, deliverables, exclusions), the catalog entries the configuration refers to and the
configuration with every tenant number unset (`blank_config` on the commercial template). Calculators stay shipped
code; an industry template is this data.

- *Who may do what.* A viewer lists and reads: the organization's own blueprints and every organization's shared,
  active ones (`mine` tells them apart; `include_archived=true` adds the organization's own archived ones). An owner
  saves one (`POST /offering-blueprints` with `{offering_key, name, description?, industry?, version?}`, 201) and
  renames, describes, shares, unshares, archives and restores the organization's own
  (`PATCH /offering-blueprints/{blueprint_id}` with any of `name`, `description`, `industry`, `shared`, `status`).
  Both writes carry the owner dependency: a member or viewer gets 403 `insufficient_role` and a machine key 403
  `machine_key_read_only`. There is no delete: archiving is `status = "archived"`, and `"active"` restores it.
- *Sharing.* Only an owner of an **internal** workspace (`core.organizations.kind`) may set `shared` true, which
  shows the blueprint to every organization; anyone else gets 403 `internal_workspace_required`. With sign-in off it is
  allowed. A shared blueprint is read-only elsewhere: a `PATCH` from another organization answers 404, as it does for a
  private one.
- *Tenancy.* The read rule is the blueprint's own, `organization_id = caller's OR (shared AND status = 'active')`,
  and a write is held to the caller's own rows. Another organization's private, unshared or archived blueprint is
  404 `blueprint_not_found`, as an unknown id is.
- *What is never stored.* No price, margin, markup, cost, unit cost, labor hour or rate, package number, policy floor,
  supplier term or customer term (`customer_term_months`): the capture nulls them, empties `tiers` and removes
  `supplier`. Structure stays (keys, names, categories, quantity rules, billing, dependencies, activities, terms text,
  currency).
  Each catalog entry stores the id of the item it was captured from (`source_item_id`) so that the organization that
  saved it can reuse that item; no read returns it. A referenced catalog item that no longer exists becomes a `none`
  cost.
- *Import.* `POST /offerings/import-sample` takes exactly one of `sample_key` or `blueprint_id` (422 otherwise) and a
  blueprint import behaves like a sample import: an inactive, unpriced draft, the same `import_key` replay,
  `dry_run` and `catalog_mapping`, and the commercial template must be enabled for the importing organization. The
  draft records `sample_key = "blueprint:<id>"`. A catalog entry is settled in this order: the caller's
  `catalog_mapping`; else the item it was captured from, when the importing organization can read it (the organization
  that saved it); else the sample rule (a new item at price 0 with no cost, or 409 `catalog_conflict` when the SKU
  exists). So a shared blueprint imported elsewhere creates zero-priced items and carries nothing of its source over.
  An archived blueprint is 409 `blueprint_archived`; one whose `template_version` is no longer the registered one is
  409 `commercial_template_unavailable`.
- *MCP.* `list_offering_blueprints`, `get_offering_blueprint` and `blueprint_id` on `import_sample_offering`. No
  tool saves, renames, shares or archives a blueprint.

**Attaching a pricing model to an existing offering.** `POST /offerings/{key}/commercial` with
`{commercial_template}` gives a legacy offering its `offering_commercial` row: a `draft` at revision 1 holding the
template's default configuration (201). It is owner only (it is not one of the member offering writes) and works only
on an **inactive** offering, so a live offering, Updraft's six keys included, is never pulled from the pickers and
publishing stays the only way a templated offering becomes active. Refusals: 404 `offering_not_found`, 404
`unknown_commercial_template`, 409 `commercial_template_disabled`, 409 `offering_already_templated`, and 409
`offering_active` ("Deactivate the offering first, or clone it").

**Categories are the tenant's own.** In a Managed Services configuration a driver's `classification` and a
component's or labor activity's `category` are slugs (`^[a-z][a-z0-9_]{0,39}$`), no longer a fixed IT list; the old
values remain as `examples` in the configuration schema, for an editor to suggest. A lawn-care offering can say
`property`, `grounds` and `seasonal`. A component may not use `package` (the package line reports under it), and an
invalid slug is 422 `invalid_config` at the field. Only `on_call` carries meaning (the 24/7 check in validation).
`TEMPLATE_VERSION` stays `1.0.0`: every stored configuration parses and hashes as before. The template's name is now
"Managed and recurring services"; its key is unchanged.

**Refusals and number rules.** A refusal is `{"detail", "code"}`, with the fields to fix written inside `detail`: the
codes include `invalid_config`, `offering_invalid`, `catalog_conflict` and `stale_revision`, and `publish_conflict`,
`stored_config_invalid`, `offering_key_taken` and `as_of_in_future`, and those named under Blueprints and the attach
route. `import_key` makes an import repeatable (a replay
returns the existing draft even when the rest of the body differs); `expected_revision` guards an edit. Money on these
routes is a JSON string. A number a caller sends must be finite, plainly written, below 1,000,000,000,000 in magnitude
and of at most 6 decimal places (`ExactDecimal`), else 422 at the field.

**What the setting does and does not protect.** `OFFER_TEMPLATES_ENABLED` is deployment-wide; the per-organization
switches are template activation and publishing. A published templated offering is an ordinary active offering: it
appears in `GET /offerings`, in Updraft's drift report (`updraft-admin capability offerings-check` would list it and
exit 1; bidding is unaffected) and in the MCP options library, and a proposal bound to it is written by the legacy path.
In the organization Updraft runs in, the six offering keys Updraft binds to stay legacy offerings (`managed_devops` is
also a sample key, so a sample is imported there under another offering key), and no templated offering is published
there until Updraft's drift check ignores keys outside its six. Drafts are inactive, so they are absent from
`GET /offerings` and the create-proposal picker; `GET /campaigns` still lists every row.

**Left out so far** (record section 3, 9.9 and 10): the front end (Plan 2, part F; the blueprint, attach and category
backend of Plan 2 is in); the Software Development and Consulting
templates (Plans 3 and 4); pinning a proposal to an offering version, a persisted quote, the approval record, the writer
path and the non-quantity discovery topics (Plan 5); creating a blank templated offering from nothing (import, clone
and attach exist);
and, later, dropping the unused `campaign` column left by the retired subscription variant, hiding `unit_cost` in the
existing catalog and quote reads, CSV catalog import and organization-wide unit tables.

## Models: Hermes only

Proposer reaches a language model only through the single local Hermes gateway. It holds one gateway key and no
model-provider key, and nothing falls back to another provider. The backend calls
`{HERMES_API_BASE}/p/<profile>/v1` with `HERMES_API_KEY` or, failing that, `API_SERVER_KEY` from the read-only file
at `HERMES_API_KEY_FILE`.

- **Roles.** Each model step belongs to a role, and each role runs on its own profile
  (`backend/app/services/llm_roles.py`): estimator, pricing, writer, sizer, gov, revision, auditor, layout, art and
  judge. The 16 reviewers are `adversary-{role}-{family}`. As declared, all specialists run
  `qwen4:35b-a3b-q4_K_M`, `art-director` uses `gpt-oss:20b`, and `cover-judge` uses the vision-capable
  `gemma4:26b-a4b-it-q8_0`, through local Ollama; the table is in
  [hermes/README.md](hermes/README.md). Hermes uses `provider: ollama` with base URL
  `http://host.docker.internal:11434/v1`, so these calls do not use a hosted model provider.
- **Per request.** A write request may name `hermes_profile`. `llm_provider` accepts only `"hermes"`; anything else
  is refused. The active `proposal_writer` agent config can set `hermes_profile` and `role_profiles`. Runs record
  `model_used` as `hermes/<profile>`.
- **Attestation.** With `HERMES_REQUIRE_ATTESTATION=true` (the compose default), a step whose profile the fresh host
  manifest does not attest fails.
- **Fallback draft.** When the writer call fails and the request did not set `force_llm`, the run is saved with
  status `fallback` and `model_used` `deterministic-fallback`: a template draft, not model output. The MCP write
  tools take `force_llm`.
- **Ledger.** Every gateway call is a row in `llm_call` (caller, profile, model, effort, tokens, outcome, latency).
  `GET /api/v1/llm/usage` totals it, `GET /api/v1/llm/usage/calls` lists rows, and `GET /api/v1/llm/status` reports
  the gateway, the manifest, the message cap, each role's profile and attestation, and any quarantined reviewer
  seats (`profiles.reviewers.quarantined`).
- **Presets and rotation.** Settings has two panels. *Model presets* applies a named mapping from
  `hermes/presets.yaml`: Standard (the declaration), Low-cost bidding or Codex outage (Grok). *Models & review*
  moves chosen profiles to another model. Both queue a request that a host watcher applies, restarting the gateway;
  they are refused with 409 while writes, reviews or other model work are in flight
  (`GET /api/v1/llm/in-flight`). The live binding can therefore differ from the declaration: read
  `GET /api/v1/llm/model-bindings` or `/llm/model-presets`. The low-cost preset swaps local Qwen slots for
  local nemotron-3.5-lightning. No cloud preset or rotation endpoint is declared (local Ollama only).

```bash
curl -s 'http://localhost:8000/api/v1/llm/hermes/health?profile=proposal-writer'   # ok: true when gateway and profile answer
curl -s http://localhost:8000/api/v1/llm/status                                    # 10 roles, each attested
```

Install, update, model rotation and troubleshooting (host or container): [hermes/README.md](hermes/README.md).
Gateway topology and history: [docs/hermes-single-gateway-operations.md](docs/hermes-single-gateway-operations.md).

## Writing a draft

`POST /proposals/{id}/agents/write-proposal` writes from the stored discovery record, and
`POST /proposals/{id}/agents/write-from-input` from pasted input or a definition snapshot.

- By default the call waits and returns the draft run. The web UI writes this way. A synchronous write never runs
  an offering's planning chain, bound offering or not: it makes no planning documents, engine run or offer, and the
  writer run's `input_json.planning_chain` is `{"status": "skipped", "reason": "sync_request"}` (a request with a
  `definition_snapshot_id` skips it as `definition_snapshot_supplied`, on either path). A caller that wants no
  planning, such as Updraft with `UPDRAFT_OFFERINGS=false`, can rely on this.
- With `?background=true` it answers 202 with a write job, and the write worker runs it. Poll
  `GET /proposals/{id}/agents/write-jobs/{job_id}` until `completed` or `failed`. The MCP write tools always use
  this path, and only this path runs an offering's planning chain. A caller that lost the job id finds the job again with
  `GET /proposals/{id}/agents/write-jobs?active=true` (the queued or running job, if any).
- One write per proposal: a second write while one is queued or running returns 409.
- A queued job reports `held: "model rotation pending"` while a model rotation is waiting; neither worker starts new
  work until it is applied.
- `PIPELINE_CONCURRENCY` sets how many background writes, and how many review panels, run at once.
- One background write runs at a time per member (the signed-in member who queued it): a member's second write (for
  another proposal) is accepted and stays `queued` until their first has settled, while other members' writes are
  started past it. A write queued by no member (sign-in off, an organization's machine key, a Sales-Funnel-Hub
  handoff) is limited by `PIPELINE_CONCURRENCY` alone.
- One generation runs at a time per workspace on the Sales Rep (`starter`) and Founder (`founder`) plans (the plan's
  `concurrent_generations`, stamped on the job as `write_job.org_concurrency` when it is queued): a workspace's second
  background write stays `queued` until its first has settled, and other workspaces' writes are started past it. A
  synchronous write (no `?background=true`) for a workspace that already has a generation running, or one in flight
  in a request, answers 409 with `detail.code` `generation_in_progress` and creates nothing; a section regeneration is
  not a full generation and is never refused for it. A job queued before migration 0037, and a job of a plan with no
  such limit, has no per-workspace limit.
- Founder jobs go first: a queued job with a higher `write_job.priority` (the plan's `queue_priority`, Founder 1, every
  other plan 0) is started before a lower one that is waiting; equal priorities start in arrival order. Priority only
  reorders waiting jobs, and each workspace's own limits bound how long another plan's jobs are passed over.
- A write the previous process was running is failed at startup, so it can be submitted again.
- A fixed-price write the model will not price fails terminally for that input, so do not retry it unchanged. The
  failed run's `error_message` **starts with** `pricing_zero_scope:`. A synchronous write answers HTTP 502, and a
  background write job's `error` reads `Proposal writer failed: pricing_zero_scope: ...` (it contains the code but
  does not start with it).

## Plan features and workspace MCP keys

Three features are by plan (`app/core/plan_features.py`, read from the plan in force on every request, never from the
request): adversarial AI review (`adversarial_reviews`), graphical covers (`graphical_covers`) and MCP access
(`mcp_access`). Founder Edition (`founder`) has all three. Sales Rep (`starter`) has review and covers at 0 and, since
spine migration 0031 (OD-2), no `mcp_access` key, so it has MCP access. A plan with no such key keeps the feature
(both plans for MCP, internal, enterprise, the older `free` and `founders`); plan `none` (no plan or trial in force,
or a payment that failed) refuses it. Editing and
exporting proposals are for both plans and check nothing. A refusal is HTTP 403 `feature_not_in_plan`, or HTTP 402
`payment_required` when the plan is `none` because a payment failed, with `detail.feature` naming the feature.

- **Review.** The plan comes first, then the workspace's review configuration (its own stored one, or the platform
  default of `ADVERSARIAL_DEFAULT_PLANS`, empty by default). A manual start on a plan without review is refused; a
  new draft of such a workspace is settled as `disabled` and never reviewed. A review already running when the plan
  changes finishes.
- **Covers.** Generate, regenerate and retry are refused; nothing is queued. A workspace without covers gets no
  automatic cover and no export is held waiting for one.
- **MCP.** A request authenticated by an API key is admitted only while its workspace's plan includes MCP access,
  which both plans do: a workspace with no plan or trial in force (403 `feature_not_in_plan`, plan `none`) or whose
  payment failed (402 `payment_required`) is refused. A cancellation or a failed payment stops the key at once and the
  same key works again when the plan returns. Keys of an internal workspace are exempt.
- **Keys.** An owner of a workspace with MCP access lists, makes and revokes the workspace's keys with
  `GET /api-keys` (`listApiKeys`), `POST /api-keys` (`createApiKey`, body `name` and optional `role` of `member` or
  `viewer`; the key is in this response only) and `DELETE /api-keys/{key_id}` (`revokeApiKey`). A member, a viewer
  or a key is refused. Listing and revoking stay open when the plan lapses. A key made there is an organization key (no
  `membership_id`; the owner is its creator).

## Adversarial review (one pass)

Every fresh draft gets **one** adversarial review by 16 Hermes reviewers: CEO, CFO, COO and CTO lenses
across local `qwen4:35b-a3b-q4_K_M`, `gpt-oss:20b` (two seats) and
`nemotron-cascade-2:30b-a3b-q4_K_M` as declared, one profile each (`adversary-{role}-{family}`).
The consolidated findings go back to the **writer**, which makes **one
master revision** within what Hoyack offers. It applies each finding, declines it as outside the offer
(citing the basis), or marks it `owner_needed`. The revision becomes the finalized draft. Nothing is
re-reviewed.

- The review is triggered by a transactional outbox, and only for fresh writer generations. Edits,
  section regenerations, imports and the revision itself never trigger another review.
- The revision may change only the narrative sections and append to scope limitations (Gov: its narrative
  sections). Pricing and every other key stay byte-identical. A text guard drops edits containing new
  commercial wording or figures, and a commitment auditor reads every new sentence.
- The round-1 verdict and score are informational. They never set run status and never block export.
- Export (DOCX, PDF, Markdown, MCP `generate_document`) returns **409** "Automatic review in progress..."
  while the review is queued, running or revising, and while an owner-answer pass is queued or running.
- Before sending, the owner reads the **"New wording to check before sending"** list (the panel in the
  workspace, the Markdown report, `authored_count` in the status). It holds the sentences the writer
  authored rather than kept word for word, because the guard's word lists cannot catch every paraphrase.

**Owner answers.** After the review is terminal, the owner can answer the `owner_needed` claims. Record each answer
with `POST /proposals/{id}/adversarial-reviews/{panel_id}/clusters/{cluster_key}/answer` (an empty answer clears
it), then start one bounded writer pass with `POST .../adversarial-reviews/{panel_id}/answers/apply` (202). The pass
is one writer call plus the commitment auditor under the same guards as the master revision, it edits only for the
answered claims, and it never starts another review. Its status is `queued`, `running`, `completed`, `no_changes` or
`failed` (`answers.last_pass.status` in the review status). Draft edits and exports return 409 while it runs.

Full design: [docs/hermes-adversarial-review-implementation.md](docs/hermes-adversarial-review-implementation.md)
and [docs/hermes-adversarial-review-swarm-spec.md](docs/hermes-adversarial-review-swarm-spec.md).

### Prerequisites

1. The Hermes gateway (`hermes-gateway.service`, user unit) serves the 26 profiles; `python hermes/bootstrap.py --apply` builds them ([hermes/README.md](hermes/README.md)).
2. `~/.hermes/secrets/proposer-ceo-api.env` contains only `API_SERVER_KEY=...`. Compose mounts it at
   `/run/secrets/hermes.env`, and the reviewers use the same key.
3. The **nonsecret manifest** `~/.hermes/proposer-manifest/review-profiles.json`. Compose mounts its
   directory read-only at `/run/hermes-manifest` (never the file: each refresh replaces the file atomically, and a
   file bind mount would keep serving the old one). The directory **must exist before `docker compose up`**
   (`bootstrap.py --apply` creates it); if it is missing, Docker creates it root-owned and empty and every
   preflight fails. Preflight and every reviewer call reject a manifest older than 24 hours, and each reviewer
   model's verified context window (`verified_models` in `hermes/profiles.yaml`, recorded in the manifest) must be
   at least the panel's `context_window_tokens`.
4. The systemd user timer `proposer-review-manifest.timer` refreshes the manifest every 6 hours. Its unit is in
   `hermes/systemd/` and `bootstrap.py --apply` installs it under `~/.config/systemd/user`. It runs
   `backend/scripts/verify_adversarial_profiles.py --hermes-root ~/.hermes --output ~/.hermes/proposer-manifest/review-profiles.json`
   with the Python the bootstrap was run with. The directory mount lets the running container see each refresh.

```bash
test -f ~/.hermes/proposer-manifest/review-profiles.json   # check before any `up`
systemctl --user list-timers proposer-review-manifest.timer
systemctl --user start proposer-review-manifest.service   # refresh now
```

### Configuration

The panel config is stored as the `proposal_adversarial_panel` agent config. You can also check
connections and enable the panel from the Adversarial review panel in the workspace.

```bash
API=http://localhost:8000/api/v1
curl -s "$API/adversarial/config"                  # current config
curl -s -X POST "$API/adversarial/preflight"       # "ready": true when all 16 reviewers pass
curl -s "$API/adversarial/config" > panel.json     # edit, then:
curl -s -X PUT "$API/adversarial/config" -H 'Content-Type: application/json' -d @panel.json
```

`PUT` stores the whole object: omitted fields revert to their defaults, so GET, edit and PUT back.
`schema_version` must be `"2.0"`. `PUT` does not run preflight, so run preflight before enabling.
Drafts written while the panel is off are settled as `disabled` and are never reviewed later; the owner
can start one manually.

| Field | Fresh-install default | Deployed row (read 2026-11-11) |
|---|---|---|
| `enabled` | `false` | `true` |
| `concurrency` (reviewers at once per panel) | `3` | `8` |
| `context_window_tokens` | `32768` | `262144` |
| `max_packet_bytes` | `100000` | `300000` |
| `token_budget` | `1500000` | `3000000` |
| `revision_timeout_seconds` (at most 3600) | `1800` | `1800` |
| `max_duration_seconds` | `5400` | `5400` |

`master_revision` is `true` with one shot per reviewer in both. A changed default never changes a stored row.
`max_rounds` is legacy and ignored.

### Monitoring and operations

```bash
curl -s "$API/proposals/<proposal_id>/automatic-review"          # optional ?run_id=<writer_run_id>
curl -s "$API/proposals/<proposal_id>/adversarial-reviews/<panel_id>/report"   # Markdown report
```

The status endpoint returns `status`/`terminal` (`draft_running`, `queued`, `running` and `revising` are
in progress), the informational `verdict`/`score`, coverage, `revision_status` (`not_needed`, `applied`,
`no_applicable_changes`, `failed`, `skipped`), `finalized_run_id`, decision counts, `authored_count`,
`commitment_flags`, the `owner_needed` list, the `answers` block and `held` while a model rotation is pending. A
review plus revision usually takes 15–30 minutes at concurrency 8 (17–26 minutes in the 2026-10-23 test pool); the
master revision alone may take up to 30 minutes, inside the panel's 90-minute budget. When a panel gets zero valid
reviews (gateway down, stale manifest), it ends `failed`, the base draft stays final and export is not blocked; the
owner can start the review again manually.

**Never rebuild or restart the backend while a panel is `queued`, `running` or `revising`.** Interrupted
calls quarantine their reviewer profiles. Check first:

```bash
curl -s "$API/llm/in-flight"     # the model work a restart would cut
docker compose exec db psql -U proposer -d proposer -c "select status, count(*) from reviewpanel group by status"
```

A reviewer call that outlasts the job timeout (600 s) also quarantines its seat, because Proposer cannot tell whether
the gateway is still running it. A quarantined seat fails every later review at once, so panels finish with fewer
than 16 valid reviews until it is cleared. `GET /llm/status` lists the seats under `profiles.reviewers.quarantined`
(with `since`, when the seat's last recorded call ended), the gateway status chip in the proposal workspace turns
red and counts them, and `backend/scripts/live_smoke.py` prints them. The status is cached for 60 seconds, so a
cleared seat can still be listed for up to a minute.

Once you have confirmed upstream is idle, release a quarantined profile:
`docker compose exec backend python scripts/recover_adversarial_profile.py --profile adversary-ceo-sol --reason '...' --confirm-upstream-idle`.

## Documents and contracts

`POST /proposals/{id}/documents/docx`, `/pdf` and `/markdown` render the latest draft, and
`GET /documents/preview` renders HTML. PDF uses headless Chromium, which is installed in the backend image.
Files land in `backend/generated_documents`, and client logos in `backend/client_assets`. The Hoyack logo
comes from `assets/`.

**Export checks.** Every export runs 18 checks over the document (`backend/app/services/export_check/`). Blocking
checks include unfilled placeholders, missing MSA fields, contact details in an Upwork-safe export, unrendered
Markdown, a total that differs from the priced total, payment wording that contradicts the terms, internal figures
in client text and a stale engine offer. Warnings include client contract details printed as generic words, warranty
language, stray dollar amounts and a missing chart. A blocked export returns **422** with
`{"detail": "export blocked", "check_report": {...}}`; fix the draft and retry, or pass `?force=true` to export
anyway with the override recorded. `POST /proposals/{id}/documents/check?format=` is the dry run: it returns the
report and saves nothing. The company profile can override a check's severity.

**Layout pass (standard PDF).** After a draft settles, the `layout-editor` profile prepares a layout kit in the
background: chart and table candidates, tightened sections, held-back filler sections and pull lines. The PDF export
measures the rendered pages and uses the kit to repair them: a body page with 25% or more free space gets a chart or
table sized to the hole, never art. An export never waits for the kit and uses at most four Chromium renders.
`POST /proposals/{id}/layout/prepare` prepares a kit on demand and `GET /proposals/{id}/layout` reports its state
(`ready`, `running`, `stale`, `failed` or `absent`).

**Cover art.** Generated art appears on the cover only. `POST /proposals/{id}/visuals/generate` has the
`art-director` profile write a cover scene and ComfyUI render the candidates using Qwen-Image 2.1 by default on both local and Cloud servers ([setup and Nano Banana Pro option](docs/qwen-image-convert.md)); it is
never started automatically and applies to standard proposals. For proposals created since the cover-judge deploy,
the `cover-judge` vision profile then picks the best candidate, or rejects them all and writes a revised scene. It
never replaces a pick made by the owner or an agent. `POST .../visuals/cover/retry` renders again from the revised
scene; it costs image credits and is never automatic. A Comfy 402 (credits or subscription) fails the queued
candidates and holds new generation for 10 minutes. `GET /proposals/{id}/visuals` lists candidates, who picked
(`picked_by`), the judge's decision and the retry budget.

The look of the PDF, DOCX and preview (WS13) comes from one module, `backend/app/services/design_tokens.py`:
colours, the Teko/Open Sans type scale (the font files are vendored in `assets/fonts/`, embedded in the PDF and
served to the preview at `/api/v1/assets/fonts/<file>`), the cover band, numbered sections and figures, the running
header and footer, tables, callouts and the at-a-glance tiles; `docx_theme.py` maps the same tokens onto Word styles.
The Word export runs no Chromium; its table of contents is a Word field, so Word asks to update fields when the file
opens. Gov exports keep their plain look. Earlier exports are stored files and keep the look they were made with.
`python backend/scripts/render_samples.py <proposal_id> --out <dir> [--pdf] [--docx] [--preview] [--raster]` renders
one proposal for a visual check without the UI (dry-run exports, a read-only database session, PNG pages via
pypdfium2); see its docstring for the environment it needs. The Markdown export is pinned by golden hashes in
`backend/tests/test_ws13_markdown_golden.py` (`WS13_GOLDEN_RECORD=1` re-records them after an intended change).

MSA templates are Markdown files in `docs/` (default `MSA-2026.md`), managed through `/msa-templates`. An
`msa_template` of blank or `none` drops the MSA. In Docker, `docs/` is mounted read-only at `/docs`, so
add or edit MSA files on the host.

**Clients.** Missing client legal details (entity type, formation jurisdiction, address) never block a proposal:
the contract prints generic words, the client reads `legal_fields_missing`, and the export check raises the
`msa_placeholder` warning. `GET /clients?legal_fields=incomplete` lists the clients to complete. A client cannot be
deleted while it has proposals (409).

## MCP server

`mcp-server/` provides 140 tools, over stdio and over Streamable HTTP. They cover clients, campaigns, offerings, agent configs and proposals;
the interview, Fireflies, recordings and sources; authoring (`write_proposal_from_input`, `write_proposal`,
`get_write_job`, `get_latest_draft`, `update_draft`, `update_gov_draft`, `regenerate_section`, cross-examination and
pain chain); the review (`get_review_status`, `get_review_report`, `answer_review_cluster`, `apply_review_answers`);
planning pricing and planning documents; the engines and defensible estimation; documents (`generate_document`,
`check_document`, ...), layout and visuals; and reference tools (company profile, dashboard, LLM status and usage,
MSA templates). The full list is in [mcp-server/README.md](mcp-server/README.md).

```bash
cd mcp-server && python -m venv .venv && .venv/bin/pip install -e .
claude mcp add proposer --env PROPOSER_API_BASE=http://localhost:8000/api/v1 -- "$PWD/.venv/bin/proposer-mcp"
```

`PROPOSER_API_TIMEOUT` defaults to 600 s. The server's built-in instructions set the protocol for agents. A write
returns a background job: poll `get_write_job`, then poll `get_review_status` until `terminal`, then call
`get_latest_draft`. Do not edit while the review runs, because an edit stops the revision. Have the owner read the
new wording when `authored_count > 0`. A blocked export lists its findings. The Hermes `ceo` profile drives Proposer
through this server: Proposer prices and `ceo` writes narrative.

Cover art is its own step: neither the write nor the review starts it. After the review is terminal call
`generate_visuals` and poll `get_visuals` until the cover slot is `approved` (the vision judge picks a candidate), then
export. The proposal skill (`mcp-server/proposer_mcp/docs/SKILL.md`, served at `/docs/skill`) lists every step.

**With sign-in on** the server needs a machine key: set `PROPOSER_API_KEY` (a `prop_` key, [Sign-in](#sign-in)) in
its environment; for the stdio server add `--env PROPOSER_API_KEY=prop_...` to the `claude mcp add` line, or put it
under the server's `env` in a Hermes profile's `mcp_servers`. A process keeps the environment it started with, so
restart a running server after adding the key. After an MCP SDK upgrade in `pyproject.toml`, reinstall the stdio venv
(`.venv/bin/pip install -e .`): an old SDK makes the server exit on import.

**Web MCP** (compose service `mcp`, port 8810, endpoint `/mcp`): the same tools. A client sends its own Proposer API
key (`Authorization: Bearer prop_...` or `X-API-Key: prop_...`; the API must accept it, and calls run as that key's
organization), or the shared `PROPOSER_MCP_TOKEN` (`python scripts/mcp_token.py`; calls run as the server's
`PROPOSER_API_KEY`). Credentials in the URL are ignored. `.env` also sets `PROPOSER_MCP_ALLOWED_HOSTS` (Host names
beyond localhost, no port; `*` accepts any; others get 421) and `PROPOSER_MCP_PUBLIC_URL` (the origin download links
use). Download links (`/files/...`) take the same credentials; the server streams the file from the backend as the
caller's key, or as its own key for the MCP token. Rebuild with
`GIT_COMMIT=$(git rev-parse --short HEAD) docker compose build mcp && docker compose up -d --no-deps mcp`.

## Sign-in

The base configuration permits a local open API when `SUPABASE_URL` is unset.
The desktop Compose override requires auth and refuses startup without that URL.
With the URL set, every `/api/v1` route
needs a caller, checked by [northstar-auth](https://github.com/hoyackagency/northstar-spine/tree/main/packages/northstar-auth)
(`backend/app/core/auth.py`) against the shared `core` schema:

- **A person** sends `Authorization: Bearer <Supabase access token>` and must belong to an organization in `core`.
  Someone in several also sends `X-Organization-Id`; without it the API answers 409 with the list.
- **A machine** (Updraft, the MCP server) sends one of Proposer's own keys, `prop_...`, as the bearer. A key belongs
  to one organization and is a `member` or a `viewer`. In `backend/`, with the app's `DATABASE_URL`:
  `python -m scripts.api_key create --organization <organization id> --name updraft` prints the key once (only its
  hash is kept); `list` and `revoke <id>` do the rest. The MCP server reads its key from `PROPOSER_API_KEY`.
- Reading (GET) takes the role `viewer`; anything else takes `member`. A refusal is `{"detail", "code"}` with 401,
  403 or 409; the codes are northstar-auth's.
- Settings writes (`PATCH /api/v1/settings/{group}`) and `PUT /company-profile` take `owner`, and so does reading
  `GET /api/v1/settings/history`. A machine key reads settings and cannot write them (403 `machine_key_read_only`);
  a member or a viewer reads them without the internal pricing.
- Three routes take no caller: `GET /health`, the fonts under `/api/v1/assets/fonts` (a stylesheet cannot send a
  header), Conch's signed callback and the Sales-Funnel-Hub handoff routes, which carry their own signature. A
  handoff's client and proposal are given the organization its signature names, so that organization's signed-in
  people see them. `tests/test_auth_routes.py` fails on any other route that takes none.
- `GET /api/v1/session` says who the API takes the caller for (`{"auth": "off"}` when sign-in is off).

**One organization per caller** (`backend/app/core/tenancy.py`). `client` and `proposal` carry `organization_id`
(revision 0021); every other proposal table is reached through `proposal_id`. A signed-in caller's database session
is held to their organization: every query returns only its clients and proposals and the rows that hang off its
proposals, a new client or proposal is given the organization, and another organization's `proposal_id` or
`client_id` answers 404, as an id that does not exist. The database also refuses a proposal whose client belongs to
another organization. With sign-in off nothing is filtered and the column stays null.

- Rows from before sign-in have no organization and are seen by no signed-in caller until
  `python -m scripts.assign_organization <organization id>` (in `backend/`; `--dry-run` counts first) gives them one.
- **Still shared across organizations:** platform model and runtime settings. Keep the
  Supabase project invitation-only until they are split.
- **Proposals settings** (the company profile) are stored per organization in `org_settings`; an organization
  without its own row reads the deployment's null row.
- The workers, the seeders and the scripts use sessions that see everything.

Requirements when it is on: the backend's database is the shared Postgres at `core` revision 0008 or later, connected as
`proposer_app` (the spine's `scripts/app_roles.sql`); the Supabase project signs with asymmetric keys, or
`SUPABASE_JWT_SECRET` is set while it still signs with HS256. Set `AUTH_REQUIRED=true` on every hosted deploy: the
app then refuses to start without `SUPABASE_URL`, instead of coming up open.

**Running on Supabase** (the office host runs on the HOYACK `Buildverse` project since 2026-11-20; runbook
`docs/ops/2026-11-19-buildverse-cutover.md`):

1. The spine's migrations bring `core` to 0008 or later, then `scripts/app_schemas.sql` and `scripts/app_roles.sql`
   create the `proposer` schema and the `proposer_app` role; set its password (`ALTER ROLE proposer_app PASSWORD ...`).
2. In the repo-root `.env` (names in `.env.example`): `PROPOSER_DATABASE_URL` (session pooler, port 5432, user
   `proposer_app.<project-ref>`, `?sslmode=require`; compose passes it to the backend as `DATABASE_URL`, and unset
   keeps the compose `db`), `SUPABASE_URL`, `SUPABASE_JWT_SECRET` (HS256 only), `AUTH_REQUIRED`, the
   `VITE_SUPABASE_*` pair and the `STORAGE_*` settings. Turn public sign-up off in the dashboard.
3. Move the data: dump the compose database, restore it into a scratch database, `ALTER SCHEMA public RENAME TO
   proposer`, dump that schema with `--no-owner --no-privileges` and restore it as `proposer_app` with
   `--single-transaction`, leaving out the dump's own `SCHEMA proposer` entry; compare row counts per table.
4. Create the organization and its owner with the spine's identity functions (`core.ensure_person`, then
   `core.create_organization` by a platform admin), then `python -m scripts.assign_organization <id>`, the machine
   keys (`python -m scripts.api_key create ...` for the MCP server, Updraft and the Hermes `ceo` profile) and
   `python -m scripts.storage_backfill --apply` ([File storage](#file-storage)).

Every remote query is a round trip (about 70 ms from the office host to the pooler), so a list endpoint must not
query per row: load what the rows share in one query (`offering_binding.read_many_with_offering`, the review
panel detail).

The frontend shows a sign-in screen when built or served with `VITE_SUPABASE_URL` and `VITE_SUPABASE_ANON_KEY`
(`frontend/src/auth/`): email and password, a password-reset link, and a choose-a-password screen for someone who
arrives on an invitation or reset link. Without the two variables it renders as before and sends no credentials.

Signing in is not enough: the caller's organization must also have the `proposer` app, which a platform admin turns on
(`core.set_organization_app`; Proposer is open to internal organizations only). Every route that takes a caller, for a
person and for a machine key alike, answers 403 `app_not_enabled` otherwise, and turning the app off applies to the next
request. Health and OpenAPI routes are open. Signed integrations authenticate independently.
Managed Sales-Funnel-Hub requests additionally require both applications to be enabled.
Explicit Sales-Funnel-Hub signers retain their separate integration grants.

### Plans: proposals per month and revisions per proposal

An organization's plan (`core.plans`, read through northstar-auth; `core` revision 0015, plans as seeded by 0018) may
set three limits. A limit the plan does not set does not limit; an installation with sign-in off, or one whose `core`
is older than 0015 (logged once as `auth.plans_unavailable`), limits nothing.

| Limit | What it counts |
|---|---|
| `proposals_per_month` | new proposals in a calendar month, UTC |
| `revisions_per_proposal` | generations of one proposal after the one that started it |
| `proposal_generations_per_month` | the older limit: every full proposal write of the month; still applied when a plan sets it |

As seeded: `none` (an organization that has not subscribed) allows 0 proposals; `free` 3 proposals a month and 3
revisions per proposal; `internal`, `founders` and `enterprise` set no limits.

- **What counts.** Each proposal write that produced a draft (`write-proposal` and `write-from-input`, queued or
  synchronous) and each section regeneration is a row of `generation_usage` (alembic 0030, `kind` 0031: `write` or
  `section`). A run that fails counts nothing, nor does the deterministic fallback draft written when the LLM is
  unavailable; planning documents count nothing (a section regeneration needs a proposal-writer run, so it never acts
  on one). Rows outlive their proposal: deleting a proposal gives nothing back.
- **Proposals and revisions.** A proposal is started by its first counted generation of either kind, a full write or
  a section regeneration, and counts toward the month that generation falls in. Every later generation of it, of
  either kind, is a revision; its revisions used are its rows less one. So a proposal that has no row yet (imported,
  or written before the ledger) starts with its first regenerated section, which is checked against
  `proposals_per_month`, and sections never take an organization past its proposals. A revision of a proposal started
  in an earlier month counts only against that proposal's revisions.
- **Whose it is.** The proposal's organization, whoever asked: a member, a machine key or a Sales-Funnel-Hub
  handoff. A member's private draft counts against the organization.
- **The check.** Before the work starts, after the proposal is found in the caller's scope (404 otherwise). A
  generation of a proposal with no row applies `proposals_per_month`; one of a proposal with a row applies
  `revisions_per_proposal`; a full write also applies `proposal_generations_per_month` when the plan sets it. Any plan
  that allows no proposals (`proposals_per_month` 0, or the plan `none` whatever it sets) refuses every generation,
  rewrites and sections included, with `plan_required`. A refusal is a 402 with
  `detail: {"code", "message", "limit_kind", "used", "in_progress", "limit", "plan", "plan_name", "resets_at"}`
  (`GenerationLimitResponse` in OpenAPI); `code` is `plan_required` then, otherwise `generation_limit_reached`, and
  `limit_kind` names the limit. A handoff is a new proposal, refused with 402 before it creates a client or a
  proposal. Reading, editing and exporting is not affected.
- **In progress.** A generation holds its place while it runs (`in_progress`): a queued or running background write,
  and a synchronous write or section regeneration, which reserves its place under the same per-organization lock as
  the check (a `write_job` row of status `reserved`, never claimed or listed) and gives it back when it is recorded
  or fails. A reservation left by a process that died stops counting after two hours and is deleted at a backend
  start after that; a start leaves live reservations alone, since another process may still be serving them.
- **`GET /api/v1/usage`** answers `{"plan", "plan_name", "plan_required", "resets_at", "proposals": {"used",
  "in_progress", "limit", "reached"}, "revisions_per_proposal", "proposal_generations": {...}}` (`UsageRead`) for the
  caller's organization; a `limit` is null when nothing sets it.
- **`GET /api/v1/proposals/{id}/usage`** answers `{"revisions": {"used", "in_progress", "limit", "reached"},
  "written"}` (`ProposalUsageRead`; 404 for a proposal the caller cannot see). `written` is true when the proposal has
  started (it has a row of either kind), so its next generation is a revision; false when its next generation starts
  a new proposal.

northstar-auth is on no package index; it comes from a tag of the private `northstar-spine` repo, so installing the
backend needs read access to it:

- **Docker**: `SPINE_READ_TOKEN=$(gh auth token) docker compose build backend` (also for `scripts/check.sh`, and as
  the repository secret `SPINE_READ_TOKEN` in CI). The image takes the token only as the BuildKit secret
  `spine_token` (`docker-compose.yml` maps the variable to it), never as a build argument; a plain `docker build`
  passes `--secret id=spine_token,env=SPINE_READ_TOKEN` (`backend/Dockerfile` has the line).
- **uv**: `uv sync` in `backend/` fetches it with your git credentials.
- **pip on a host**: install it first, then the backend as before:
  `pip install "northstar-auth @ git+https://github.com/hoyackagency/northstar-spine@auth-v0.4.0#subdirectory=packages/northstar-auth"`.
  It needs Python 3.12.

## File storage

Proposer works on local files: exports under `GENERATED_DOCUMENTS_DIR`, client logos and cover images under
`CLIENT_ASSETS_DIR`, MSA templates in the MSA directory. The desktop uses the private `proposer` bucket. The backend receives the S3 pair
from Infisical at `northstar-internal`, `prod:/apps/proposer`. A deployment with no
bucket keeps these files on disk. With `STORAGE_BUCKET`, `STORAGE_S3_ENDPOINT`, `STORAGE_S3_ACCESS_KEY_ID` and
`STORAGE_S3_SECRET_ACCESS_KEY` set (and `STORAGE_S3_REGION`), or with `STORAGE_BUCKET`, `STORAGE_SUPABASE_URL` and
`STORAGE_SUPABASE_SECRET_KEY` (Supabase Storage over its REST API with the project's secret key, as the staging
deployment runs it), the disk is a working copy and the bucket holds the files (`backend/app/services/file_store.py`): a file is put in the bucket when it is written, fetched from
it when the disk lacks it, and removed from it when it is deleted. A container that starts with an empty disk
serves what an earlier one wrote. An export is in the bucket before its row is saved; if the bucket refuses, the
export fails and leaves nothing (HTTP 502). MSA templates are fetched once at startup, because they are listed from
disk. The app refuses to start with half the settings, or with a bucket it cannot reach.

Object keys are `documents/<file>`, `client-assets/<client id>.<ext>`, `client-assets/visuals/<proposal id>/<file>`
and `msa-templates/<file>`. They carry no organization: the bucket is private and only the app reads it, for a
caller already held to their organization. Not in the bucket: the chart cache (rebuilt on demand) and the Conch
spool (recordings on their way to Conch), so a recording whose upload is interrupted by a restart is uploaded again.

For Supabase Storage the endpoint is `https://<project-ref>.storage.supabase.co/storage/v1/s3` and the keys come
from the dashboard (Storage, S3 connection). Files that exist before the bucket is configured are not copied in by the
app: run `python -m scripts.storage_backfill` (a dry run that counts) and then `--apply` with the deployment's
settings, for example in a one-off container: `docker compose run --rm --no-deps --entrypoint python backend -m
scripts.storage_backfill --apply`. It is safe to run again.

Supabase Storage refuses object names with characters outside ASCII letters, digits and `` /&$@=;:+,?!*'()_.-``
(an en or em dash, square brackets, `~`, `%`, accented letters), and export names keep their title's punctuation. So
the part of a key under its root is escaped: any other character becomes `=` and the hex of its UTF-8 bytes (`—` is
`=E2=80=94`), and `=` itself is `=3D`. The file on disk and the database rows keep the real name.

The startup pull of the MSA templates leaves a template alone when the disk already has it at the same size, and logs
`storage.pull_skipped` (the startup goes on) for one the disk refuses: compose mounts `./docs` read-only.

## Running and deploying

Run Docker only from **this checkout** (`/home/hoyack/work/proposer`, compose project `proposer`). It
holds `.env`, `assets/` and the Postgres volume. Running compose from another worktree creates a separate
project with an empty database, and a missing `./.env` becomes a directory.

The repo `.env` is gitignored and mounted read-only at `/app/.env`, where the backend reads its settings. It holds
the integration keys (`FIREFLIES_API_KEY`, `COMFY_CLOUD_API_KEY`, the `CONCH_*` values) and no model-provider key.
Compose also reads it for interpolation: `POSTGRES_DB`/`USER`/`PASSWORD`/`PORT`,
`HERMES_API_BASE` (default `http://host.docker.internal:8642`), `HERMES_PROFILE` and `HERMES_WRITER_PROFILES`
(default `proposal-writer`), `HERMES_ENV_FILE` and `HERMES_REVIEW_MANIFEST_DIR` (host paths of the mounted key file
and manifest directory), `HERMES_REQUIRE_ATTESTATION` (default `true`), `HERMES_MAX_MESSAGE_CHARS` and
`PIPELINE_CONCURRENCY` (default `3`).

Compose also bind-mounts `./hermes/state` read-only and `./hermes/state/requests` writable, for model rotation.
`python hermes/bootstrap.py --apply` creates those folders; run it before the first `docker compose up`, or Docker
creates them root-owned and the host watcher refuses them.

Other backend settings (`backend/app/core/config.py`, set as env vars; `backend/.env.example` lists them):

| Variable | Default |
|---|---|
| `DATABASE_URL` | `sqlite:///./proposer.db`; compose sets the compose Postgres, or `PROPOSER_DATABASE_URL` from `.env` ([Sign-in](#sign-in)) |
| `SUPABASE_URL`, `SUPABASE_JWT_SECRET`, `AUTH_REQUIRED` | unset, unset, `false`: [Sign-in](#sign-in) |
| `OFFER_TEMPLATES_ENABLED` | `false`: commercial templates, sample offerings and their routes answer 404 until set. It must also be listed in every compose override passed with `-f`: an override replaces the backend's environment list (`environment: !override`), so a value only in `.env` never reaches the container; read at start, so recreate the backend after a change |
| `STORAGE_BUCKET`, `STORAGE_S3_ENDPOINT`, `STORAGE_S3_REGION`, `STORAGE_S3_ACCESS_KEY_ID`, `STORAGE_S3_SECRET_ACCESS_KEY` | unset (`us-east-1` for the region): [File storage](#file-storage) |
| `HERMES_API_KEY_FILE`, `HERMES_MODEL_ALIAS`, `HERMES_TIMEOUT_SECONDS` | `/run/secrets/hermes.env`, `hermes-agent`, `1800` |
| `HERMES_WRITER_PROFILES` | `proposal-writer`: extra profiles a write may name, comma-separated; the role profiles are always allowed |
| `ADVERSARIAL_DEFAULT_PLANS` | empty (unset): comma-separated plan keys whose customer workspaces get automatic adversarial review enabled when they have no review configuration of their own, matched on the exact plan key (`founder` never matches the legacy `founders`); never for plan `none`, an internal workspace, or a plan whose `adversarial_reviews` limit is 0. A workspace's own stored configuration always wins and a draft settled as disabled before the setting was set is never reviewed later. Empty means no workspace gets review by default; the value for staging and production is the owner's decision |
| `HERMES_REQUIRE_ATTESTATION` | `false` in code; compose sets `true` |
| `HERMES_MAX_MESSAGE_CHARS` | unset; it can only lower the message cap the manifest attests |
| `HERMES_REVIEW_MANIFEST_FILE` | `/run/hermes-manifest/review-profiles.json` |
| `GOV_SECTION_WORKERS`, `GOV_SECTION_REASONING_EFFORT` | `4` (1-8 sections written at once), `high` (sent to the gateway for the Gov outline and section calls; empty = each profile's own effort) |
| `PRICING_REASONING_EFFORT` | `high`: sent for the pricing tasks; empty = each profile's own effort |
| `ADVERSARIAL_WORKER_ENABLED` | `true`: the review worker and the layout worker (set `false` for API-only processes) |
| `WRITE_WORKER_ENABLED` | `true`: the write worker runs background writes (`?background=true`) and planning-document generation; set `false` for API-only processes |
| `VISUALS_WORKER_ENABLED` | `true`: cover art generation and the cover judge |
| `PIPELINE_CONCURRENCY` | `1` in code, `3` in compose: how many background writes, and how many review panels, run at once (each counted separately; an owner-answer pass counts as a panel). Within that, one background write runs at a time per member. Neither worker starts new work while a model rotation request is queued. Each panel runs up to 8 reviewers at once, so the Hermes gateway's `gateway.api_server.max_concurrent_runs` (declared in `hermes/profiles.yaml`, 32) must cover 8 × this value plus writers; a reviewer that meets the cap's HTTP 429 waits up to 300 s before failing |
| `OFFERING_PLANNING_BUDGET_SECONDS` | `1800`: the time budget of an offering's planning chain before a background write |
| `PLANNING_HOURS_PER_STORY_POINT` | `4`: the owner's hours per story point for story-point proposals; generation states it in the Jira plan prompt and overwrites the model's `hours_per_story_point` on every task (empty or `0` keeps the model's rate) |
| `PLANNING_EFFICIENCY_FACTOR`, `PLANNING_SPRINT_HOURS`, `PLANNING_POC_FLOOR_HOURS`, `PLANNING_MAX_HOURS` | `5.0`, `100`, `16`, `1000` |
| `PLANNING_HISTORICAL_FEE_BAND_LOW`, `PLANNING_HISTORICAL_FEE_BAND_HIGH`, `PLANNING_CATALOG_VERSION` | `1000`, `100000`, `2026-10-09.1` |
| `COMFYUI_SERVER` | Compose defaults to `host.docker.internal:18888`, the WSL relay to `192.168.0.30:8288`, so ComfyUI does not share the Ollama GPU. An empty value uses the legacy Cloud settings. |
| `COMFYUI_API_KEY`, `COMFYUI_MODEL`, `COMFYUI_TEXT_ENCODER`, `COMFYUI_VAE` | See [local and Cloud setup](docs/qwen-image-convert.md). |
| `COMFY_CLOUD_API_KEY`, `COMFY_CLOUD_BASE_URL` | Legacy Cloud key and base URL. Defaults to an unset key and `https://cloud.comfy.org`. |
| `VISUALS_JOB_TIMEOUT_MINUTES`, `VISUALS_ART_DIRECTION_TIMEOUT_SECONDS` | `30`, `240` |
| `FIREFLIES_API_KEY` | unset |
| `CONCH_*` | see "Conch recordings"; off by default |
| `GENERATED_DOCUMENTS_DIR`, `CLIENT_ASSETS_DIR`, `CONCH_SPOOL_DIR`, `CORS_ORIGIN_REGEX` | set by compose |

`PROPOSER_STATUS_KEY_FILE` (compose: `/run/secrets/proposer/proposer_status_key`, delivered by the fleet as
`PROPOSER_STATUS_KEY`) holds the platform status key. Only the fleet and the northstar-spine platform API hold it; it
is not a sign-in and no person or `prop_` key can stand in for it. It opens two routes and nothing else:
`GET /api/v1/integrations/status` (the state of the Fireflies and Comfy Cloud key files, and HMAC fingerprints keyed on
the status key, never a value) and `POST /api/v1/integrations/status/{integration}/test` (one word: `working`,
`refused`, `unreachable` or `not_set`). The file is re-read when it changes. It has no settings field, so a missing or
empty file never stops startup; both routes then answer 404. Settings → Keys reads them through the platform API.

Source is copied into the images at build time, so every code change needs a rebuild. Deploy only when no write,
review or answer pass is running. Tag the current images for rollback first (existing tags look like
`before-offerings-20261111`):

```bash
cd /home/hoyack/work/proposer
test -f .env && test -f ~/.hermes/secrets/proposer-ceo-api.env && test -f ~/.hermes/proposer-manifest/review-profiles.json && test -d hermes/state/requests
curl -s -H "Authorization: Bearer $PROPOSER_API_KEY" http://localhost:8000/api/v1/llm/in-flight   # nothing a restart would cut (the key only with sign-in on)
docker logs proposer-backend-1 2>&1 | grep db.migrate | tail -1   # the rollback target: its to= value
docker tag proposer-backend:latest proposer-backend:before-<change>-<yyyymmdd>
docker tag proposer-frontend:latest proposer-frontend:before-<change>-<yyyymmdd>
docker tag proposer-mcp:latest proposer-mcp:before-<change>-<yyyymmdd>
docker compose up -d --build backend mcp frontend
curl -s http://localhost:8000/health
docker compose exec backend ls -l /run/hermes-manifest/review-profiles.json   # must be a regular file
docker logs proposer-backend-1 2>&1 | grep db.migrate | tail -1   # its to= value is the new head
docker tag proposer-backend:latest proposer-backend:<change>-<yyyymmdd>   # the new build, kept for a redeploy
docker tag proposer-frontend:latest proposer-frontend:<change>-<yyyymmdd>
docker tag proposer-mcp:latest proposer-mcp:<change>-<yyyymmdd>
```

Run every `docker compose` command of a deploy or rollback with the `-f` list the running project uses
(`docker inspect proposer-backend-1 --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}'`).

Rebuild the image after a change to `hermes/profiles.yaml` too: the backend carries a copy of the declaration.

**Rollback.** Write down two revisions at every deploy, both read from the running backend's last
`db.migrate from=... to=...` log line and never taken from the files of a checkout: the rollback target, its `to=`
value before the deploy, and the new head, its `to=` value after it.

1. **Turn the feature off first.** This step is reversible and keeps the new image. Set the gating setting off
   (`OFFER_TEMPLATES_ENABLED=false` in the deploy directory's `.env`, which reaches the backend only through the
   environment list of every compose file passed with `-f`; see the settings table) and recreate the backend:
   `docker compose up -d --no-build --force-recreate backend`. Settings are read at start, so editing `.env` alone
   changes nothing. Then the commercial-template routes, and so the seventeen MCP tools (the MCP server
   reads no setting; it relays the backend's 404), answer 404. The code stays in the image, and an offering already
   published stays an active offering (see "What the setting does and does not protect" under Commercial templates).
2. **Image rollback.** The backend runs `alembic upgrade head` at start, and an image that does not contain the
   revision recorded in the database does not start (Alembic: "Can't locate revision identified by ..."). A retag
   alone therefore works only when the newer build added no revision. Otherwise, with the newer backend still
   running, list the revisions to undo, `docker compose exec backend alembic -c /app/alembic.ini history -r
   <target>:head`, and read each one's downgrade. For this release, `0035`'s downgrade drops `offering_blueprint` with its rows, `0034`'s downgrade drops the five
   commercial-template tables (`offering_template_activation`, `offering_commercial`, `offering_version`,
   `catalog_cost_version`, `labor_role`) with their rows, `0033_retire_thunderstaff`, a data revision, restores
   nothing, and `0032_proposal_owner` drops the proposal owner and API key creator columns; an older revision in the
   range runs its own downgrade too. Before downgrading, list the templated
   offerings with a read-only query, `SELECT c.offering_key, c.is_active, oc.status FROM campaign c JOIN
   offering_commercial oc ON oc.offering_id = c.id`. The downgrade leaves their `campaign` rows (drafts included) and the sample catalog items (`source`
   `sample`, `SAMPLE-...` SKUs, price 0) in place as legacy rows without the activation guard: under the old image
   `PATCH /offerings/{key}` can activate one, and it then shows in `GET /offerings` and in Updraft's drift report.
   Keep the list and leave every listed key inactive while the old image runs. Then, from the newer image,
   `docker compose exec backend alembic -c /app/alembic.ini downgrade <target>`, retag the saved
   `before-<change>-<yyyymmdd>` images of backend, frontend and mcp as `latest`, and run
   `docker compose up -d --no-build --force-recreate backend mcp frontend`.
3. **Prefer `downgrade`; use `stamp` only to keep the five tables' rows, and never below `0033`.** A `stamp` moves
   the recorded revision without running anything, and a later stamp forward skips every upgrade in between. It
   suits only a target whose skipped revisions add tables that the stamp left in place: here a target of `0033` (an
   image that already contains it) when the five tables hold rows worth keeping. Below `0033`, use `downgrade`: the
   old image re-seeds the retired Thunderstaff rows, and a stamp forward would skip `0033`'s cleanup. The stamp path is
   `docker compose exec backend alembic -c /app/alembic.ini stamp <target>` from the newer image, then the same
   retag and `up` as above. To start the newer image again after a stamp, never use `docker compose up --build`: it
   starts the image at once, whose `upgrade head` re-creates the tables that are still there, and the backend does
   not start. First make the newer build `latest` without starting it (retag its saved `<change>-<yyyymmdd>`
   images), then run `docker compose run --rm --no-deps backend alembic -c /app/alembic.ini stamp <new head>` (that
   container runs the newer image, which knows that revision), then
   `docker compose up -d --no-build --force-recreate backend mcp frontend`.

**This release on staging.** The commands above are for the desktop compose project. On staging, two pull requests
of this release each add a revision: the Thunderstaff retirement (`chore/retire-thunderstaff`, `0033`) and the
commercial-template foundation (`feat/offer-templates-foundation`, `0034`); the Managed Services and MCP pull requests
add none. Follow "Staging: a merge that adds a revision" under [Migrations](#migrations) with one window for both: stop
the redeploy, merge the retirement and then the foundation, pin `PROPOSER_REF` once to the foundation's merge commit,
and deploy, so that `migrate` ends `MIGRATE OK` at `0034` and `proposer-api` logs `db.schema_current revision=0034`.
The blueprint pull request (`feat/offering-blueprints`) adds `0035`, one new table (`offering_blueprint`) whose
downgrade drops it with its rows: merge it by the same steps, ending `MIGRATE OK` at `0035` and
`db.schema_current revision=0035`.
This pull request adds `0036`, a nullable `target_margin` column on `catalog_item` whose downgrade drops it with its
values; merge it by the same steps, ending `MIGRATE OK` at `0036` and `db.schema_current revision=0036`.
Read the revision staging is at before you start from `proposer-api`'s last `db.schema_current` line, not from a
checkout. Merge the other two after the variable is restored; their redeploys need no new pin. Staging's
`proposer-api` does not set `OFFER_TEMPLATES_ENABLED` (spine `deploy/railway/services.yaml`), so the routes answer 404
after the deploy until that variable is added there and the service redeployed. The rollback steps above use the
compose project and do not apply to staging as written.

Backend `http://localhost:8000`, frontend `http://localhost:5175`. Without Docker, run
`pip install -e ".[dev]" && uvicorn app.main:app --reload` in `backend/` (SQLite unless `DATABASE_URL` is
set) and `npm install && npm run dev` in `frontend/`.

## Tests

```bash
(cd backend && ~/anaconda3/envs/proposer/bin/python -m pytest -q -p no:cacheprovider)   # host conda env "proposer"
(cd frontend && npm run build)                                                        # tsc type-check + Vite build
(cd frontend && npm test)                                                             # Vitest component tests
(cd mcp-server && .venv/bin/python -m pytest -q)                                      # needs .venv/bin/pip install -e ".[dev]"
```

**Running the checks.** `scripts/check.sh` is the merge gate: it builds the `test` stage of the backend
image and runs every suite (backend including the `pipeline` end-to-end scenarios, MCP, frontend build,
and the Playwright `smoke` test) in Docker against a throwaway Postgres, so a clean checkout needs only
Docker. It runs in its own compose project, `proposer-gate`, so it never touches the live stack.
`scripts/check.sh --host` runs the backend suite, the MCP suite and the frontend build on the host (`PYTHON` picks
the interpreter, e.g. `PYTHON=~/anaconda3/envs/proposer/bin/python scripts/check.sh --host`); the smoke runs there
only when playwright and `frontend/dist` are present, and skips otherwise. For the quickest backend loop use
`pytest -m "not pipeline and not smoke"` in `backend/`. `scripts/install-hooks.sh` installs a pre-push hook
that runs the gate (`git push --no-verify` skips it), and CI (`.github/workflows/ci.yml`, on push and pull request)
runs the same Docker gate. The Vitest component tests (`npm test`) are not part of the gate; run them by hand after
a frontend change.

`python backend/scripts/live_smoke.py` is a budgeted real-Hermes smoke of the running stack: one write, one review
panel and one PDF export, about 10 minutes. With sign-in on, export `PROPOSER_API_KEY` (a `prop_` machine key) first; it is
sent as the bearer. Exit codes: 0 ok, 1 refused or failed call, 2 stack unhealthy, 3 review
timeout, 4 export error, 5 review ended without a completed 16-reviewer panel, 6 no gateway ledger row for the
write, 7 a ledger row ran on a profile other than its caller's role profile. It appends a line to
`docs/ops/live-smoke-log.md`; run it before any deploy that changes the writer, the review, the Hermes client,
prompts or profiles.

The backend suite (6,418 tests collected as of 2026-11-11, of which 25 are `pipeline` and 1 is `smoke`) uses SQLite
fixtures and needs no Postgres, except `tests/pipeline/test_migrations.py`, which runs on Postgres only and needs
`PIPELINE_DATABASE_URL` (it skips without it; `scripts/check.sh` supplies one). Some engine tests skip on a checkout
without the gitignored LMI mechanics files under `docs/`. `tests/test_auth_postgres.py` checks sign-in against a
scratch database built from the spine's migrations; it needs `AUTH_TEST_POSTGRES_URL` (a superuser URL of any
Postgres server) and a `northstar-spine` checkout beside this repo (or `SPINE_PATH`), and skips without them, as it
does inside the Docker gate. The MCP suite has 448 tests, and the frontend has 14
Vitest files. `scripts/check.sh --host` deselects
`tests/test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references` when `chromium` resolves to the snap
build: snap Chromium's `/tmp` is private, so the PDF never appears where pytest expects it. With `/snap/bin` off
`PATH` (so a non-snap Chrome is used), the test runs and passes.

`backend/scripts/test.sh` runs pytest via `docker compose run` of the backend service. It runs **as
root**, with `backend/` bind-mounted **writable** at `/src`, so root-owned cache files can land in your
tree. It also inherits the service's `DATABASE_URL`, which points at the live Postgres. Prefer the host
command or the gate.

**Controlled Acme validation** uses scripted reviewers and writer, a temporary SQLite database and no
provider calls. Run it in a throwaway container from the backend image (it has `/usr/bin/chromium`),
never against live Postgres:

```bash
npm run build --prefix frontend && OUT=$(mktemp -d)
docker run --rm --user 1000:1000 -e HOME=/tmp --tmpfs /docs:uid=1000,gid=1000 \
  -v "$PWD/backend:/src:ro" -v "$PWD/frontend/dist:/dist:ro" -v "$OUT:/out" \
  -e PYTHONPATH=/src -e PYTHONDONTWRITEBYTECODE=1 -e DATABASE_URL=sqlite:////tmp/acme.db \
  -w /tmp proposer-backend:latest sh -c '
  pip install -q --user --no-warn-script-location playwright pytest httpx &&
  python /src/scripts/validate_automatic_review_acme.py --frontend-dist /dist --output /out/one-pass &&
  python /src/scripts/validate_automatic_review_acme.py --frontend-dist /dist --scenario revision-fails --output /out/revision-fails &&
  python /src/scripts/validate_adversarial_acme.py --frontend-dist /dist --output /out/browser'
```

Three more validation scripts are available. `validate_live_review_acme.py` runs one real 16-profile
review in a temporary database; it costs inference, and `--master-revision` adds the real writer revision.
`validate_gov_acme.py` validates the Gov template on the synthetic Acme RFP, and `validate_gov_browser.py`
is a Playwright UI smoke test of that draft against an isolated test server (`GOV_UI_URL`).

## Migrations

Alembic owns the Postgres schema (revisions `0001` to `0037` in `backend/alembic/versions/`; `0033` is the
data-only Thunderstaff retirement, whose downgrade restores nothing, `0034` adds the five commercial-template
tables, which its downgrade drops, `0035` adds `offering_blueprint`, which its downgrade drops, `0036` adds
`catalog_item.target_margin`, which its downgrade drops, and `0037` adds `write_job.priority` and
`write_job.org_concurrency`, which its downgrade drops); `docs/schema.md` (local, not committed) describes the
tables, delete semantics and the workflow. From the repository root, with
`DATABASE_URL` naming a Postgres:

```bash
alembic -c backend/alembic.ini upgrade head                          # the app does this at startup
alembic -c backend/alembic.ini current
alembic -c backend/alembic.ini revision --autogenerate -m "..."      # then read the revision it writes
```

The old one-off SQLite-to-Postgres copy script is retired; git history keeps it. Never commit `backend/proposer.db`.

**Staging: a merge that adds a revision.** Every push to main builds the `proposer-api` image
(`.github/workflows/image.yml`), pushes `:staging` and redeploys that Railway service at once. Staging runs it with
`PROPOSER_RUN_MIGRATIONS=0`: the app never upgrades the database, and it refuses to start unless the database is at the
build's head (`check_schema_current` in `backend/app/core/db.py`). Only spine's one-shot `migrate` service upgrades
it, with the revisions of the Proposer commit pinned as `PROPOSER_REF` in spine `deploy/railway/services.yaml`, and
`ns-deploy railway deploy` refuses a pin that is not on Proposer main. So the pin cannot be bumped before such a merge,
and the merge's own redeploy fails its healthcheck (the old container keeps serving) and fails the image run. Merge a
pull request that adds a revision in this order:

1. Stop the automatic redeploy. Write down the repository variable `RAILWAY_PROJECT_ID`
   (`gh variable get RAILWAY_PROJECT_ID -R hoyackagency/proposer`), then delete it
   (`gh variable delete RAILWAY_PROJECT_ID -R hoyackagency/proposer`). The image run then pushes the image and only
   warns ("Railway not redeployed").
2. Merge. Merge any other ready pull request that adds a revision now too, so that one window covers them all.
3. In spine, set `migrate`'s `PROPOSER_REF` to the new Proposer main commit (all 40 hex characters), merge that, and
   wait for spine's `migrate-image` run to push `northstar-migrate:staging`.
4. From that spine main: `ns-deploy railway apply --apply`, then
   `ns-deploy railway deploy --service migrate --service proposer-api`. `migrate` runs first and must end
   `MIGRATE OK`; `proposer-api` then pulls `:staging`, and its start logs `db.schema_current revision=<new head>`.
5. Restore the variable: `gh variable set RAILWAY_PROJECT_ID -R hoyackagency/proposer --body <value>`.

Between `migrate` and the new `proposer-api` the old container serves on the newer schema. The check runs only at
start, so it keeps serving, but a restart of it in that window is refused; step 4 runs both in one command to keep the
window short. If the redeploy was not stopped, the failed image run is expected: go on from step 3.

## Repository conventions

`docs/`, `assets/` (except `assets/fonts/`), `inputs/`, `outputs/`, `temp/`, generated documents, client assets and
`*.db` are gitignored. `docs/` holds the MSA templates and local specs. Only eight docs are committed (force-added):
`gov-proposal-template-spec.md`, `gov-template-validation.md`, `hermes-adversarial-review-swarm-spec.md`,
`hermes-adversarial-review-implementation.md`, `hermes-single-gateway-operations.md`, `qwen-image-convert.md`,
`offer-template-system-spec.md` and `offer-template-system-design-record.md`. To commit a new
doc there, use `git add -f`. [AGENT.md](AGENT.md) is the founding brief with a current implementation summary;
[hermes/README.md](hermes/README.md) is the Hermes runbook and [mcp-server/README.md](mcp-server/README.md) the MCP
tool reference.

For a fresh Northstar membership, export the versioned Proposer templates from
the repository root with `python -m hermes.export_profiles`. The export reads
the checked-in profile declaration and generates organization-neutral role instructions.
The original Hoyack-specific prompts stay with the existing deployment. Host overrides,
operator login files and running agent state are excluded. The Spine allocator
uses this export only for memberships entitled to Proposer.

On the membership pilot branch a single Sales handoff signer must be bound to
its organization UUID through `SALES_FUNNEL_HUB_ORGANIZATION_ID`. The desktop
override binds its existing signer to Hoyack. For multiple organizations, set
`SALES_FUNNEL_HUB_SIGNERS_DIR` to a private read-only directory of raw signing
keys named by canonical organization UUID. That directory takes precedence
over the single signer for every handoff route. Each explicit signer must match the organization's SFH override.
When managed delivery is configured, an organization with no explicit signer uses the
derived key and the current organization entitlements.

Signed-in organizations keep their MSA templates in their own directory under
`GENERATED_DOCUMENTS_DIR/organization-msa/<organization UUID>`. Bucket-backed
deployments use the matching `documents/organization-msa/` prefix. Set
`LEGACY_MSA_ORGANIZATION_ID` to the single organization that owns the existing
shared MSA files. The desktop override binds those files to Hoyack. A new
organization uploads its own terms before attaching an MSA.

Revision 0022 scopes campaigns and offerings to the signed-in organization.
Offering keys are unique within each organization. For an existing single-tenant
deployment, apply the migration, then run
`python -m scripts.assign_organization <organization UUID> --campaigns --dry-run`
from the backend with its database configuration. Review the counts, then rerun
without `--dry-run` to assign legacy rows to their owner before reopening traffic.
This command also assigns any previously unassigned clients and proposals, and with `--campaigns` the
commercial-template rows of those offerings and any blueprint saved without an organization.

Revision 0023 scopes company profiles and agent configurations to the owning
organization. Organization owners write these settings. New organization
profiles start without historical experience. Add `--agent-configs` to the
legacy ownership command to assign the existing profile and agent settings
during cutover.

## License

Copyright (C) 2026 Hoyack LLC.

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU Affero General Public License as published by the Free Software Foundation, either version 3
of the License, or (at your option) any later version.
It is distributed WITHOUT ANY WARRANTY. See [LICENSE](LICENSE) for the full text.

If you run a modified version of this software as a network service, the AGPL requires you to
offer its users the corresponding source code.
