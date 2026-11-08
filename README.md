# Hoyack Proposer

Proposer writes Hoyack client proposals. It turns discovery material (an interview, pasted notes or a
Fireflies meeting) into a priced, structured draft, has the draft attacked once by a 16-reviewer
adversarial panel, lets the writer make one master revision, and exports the result as DOCX, PDF or
Markdown with an optional Master Services Agreement. A stdio MCP server exposes the same workflow to AI
agents, including the Hermes `ceo` profile.

## Architecture

| Piece | What it is |
|---|---|
| `backend/` | FastAPI + SQLModel on Python 3.12. The writer calls Hermes profiles directly (`hermes_client`, `llm_tasks`). PDF export shells out to headless Chromium. |
| `frontend/` | React 18 + TypeScript + Chakra UI + TanStack Query, served by the Vite dev server on port 5175, which proxies `/api` to the backend. |
| `db` | Postgres 16 in Docker, named volume `postgres_data`. This is the live data; the `proposer.db` SQLite files in the repo are local leftovers. |
| Review worker | A daemon thread started in the FastAPI lifespan (`ADVERSARIAL_WORKER_ENABLED`, default on). It drains the review outbox and runs panels. |
| `mcp-server/` | FastMCP stdio server, a thin HTTP proxy over the REST API. |
| Hermes gateway | Optional, on the host (`127.0.0.1:8642`). It serves Proposer's 24 profiles (seven specialists, `proposal-writer` among them, `art-director` and the 16 reviewers), declared in `hermes/profiles.yaml`. |

Alembic owns the Postgres schema (`backend/alembic/`). On startup `init_db()` (`backend/app/core/db.py`) upgrades
Postgres to the newest revision in process, in one transaction, and logs one `db.migrate` line; against a database
already at head it changes nothing. The baseline revision recognises a database from before Alembic and adopts it, so
nothing is ever stamped by hand. SQLite (the unit tests, a host dev server) is built with
`SQLModel.metadata.create_all` instead and never runs Alembic. Either way `init_db()` then seeds the default
campaigns, agent configs and company profile. To change the schema, change the models, run
`alembic -c backend/alembic.ini revision --autogenerate -m "..."` from the repository root with `DATABASE_URL`
naming a Postgres at head, and read the revision it writes before committing it.

API routes live under `/api/v1` (`backend/app/api/routes/`); `GET /health` returns `{"status": "ok"}`.

## Proposal templates

- **Default (Hoyack consultative).** Overview and objectives, issues you face, solutions that define
  success, scope limitations (can be hidden per proposal), pricing and an executive summary with
  signature, followed by the MSA. Seeded campaign: *AI Automation*.
- **Thunderstaff subscription.** Campaign variant `thunderstaff_subscription` with its own writer config
  (`thunderstaff_writer`). It sells an operated system as a monthly subscription. Pricing is a Python port
  of Thunderstaff's recurring-pricing and ROI code: per-connector tiers, a platform fee, the commitment
  term, a setup fee and an amortized build cost. The ROI table is omitted when its inputs are incomplete.
- **Founding Design Partner.** A seeded campaign on the Thunderstaff variant: flat per-connector rate, no
  platform fee, one partner credit applied to build and monthly, and list price and credit shown as
  separate lines.
- **Planning and audit engagements.** Pass `engagement_kind` = `greenfield`, `brownfield` or `audit`
  (tier `poc`, `sprint` or `program`, optional) to write a fixed-price planning proposal. The model only
  sizes the scope; `services/pricing/planning.py` prices it from the planning catalog. The draft carries a
  `planning_table` and never prices implementation. A planning price guard sets `needs_review` when a
  figure outside the planning fee appears.
- **Gov.** A proposal-level document profile (`proposal_template: "gov"`), independent of campaign and
  provider. It has fixed sections, among them a requirements traceability matrix, technical approach,
  staffing, schedule and acceptance, quality and risk, past performance and an engine-filled price/cost
  section, plus linked review items. Optional bid context holds requirements, evaluation factors and
  experience. The MSA is omitted unless `gov_attach_msa` is set. See
  [docs/gov-proposal-template-spec.md](docs/gov-proposal-template-spec.md) and
  [docs/gov-template-validation.md](docs/gov-template-validation.md).

Every draft is an `AgentRun` (`proposal_writer`). Edits and section regenerations save new runs, so
history is kept. Normalized proposals can be imported: `POST /api/v1/imports/scan-proposal` writes
nothing and reports what it found, then `POST /api/v1/proposals/import` commits the reviewed report.

Charts and cover art are enabled by default (`include_charts`, `include_visuals`). Cover art must also
be generated and a candidate selected in the Visuals panel before it prints. Graphs require supported
source data. Advisory offers with a block pricing table (Proposal scope, Hourly rate, Hours per block,
Block 1 fee) show the shared hour allowance and its arithmetic value at the stated rate, rather than a
delivery timeline or invoice forecast. These block exports preserve the approved narrative instead of
inserting layout-generated prose. Inconsistent block prices are not charted.

## Campaigns

A campaign is a reusable blueprint: voice and tone, win themes, target client, default deliverables and
exclusions, a default pricing table and method, and the variant (`hoyack_consultative` or
`thunderstaff_subscription`). Attach one or more campaigns to every proposal. The first campaign that
names a non-default variant picks the variant.

## Discovery

- **Interview:** `POST /proposals/{id}/interview/start`, `/answer`, `GET /status`.
- **Pasted notes or a transcript:** `POST /proposals/{id}/agents/write-from-input` takes raw input, plus
  optional owner `adversarial_constraints`, provider and pricing options, and writes the draft in one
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

## Pricing

- **Per-proposal calculators** (`/proposals/{id}/pricing/...`): time and materials, labor value,
  planning, and value pricing (lost opportunity, revenue enablement, risk reduction, strategic data
  value). Pricing methods: `auto`, `t_and_m`, `fixed_price`, `value_pricing`, `subscription`, `license`.
- **Default drafts:** a pricing model call produces a cost model (hours, billing rate, budget,
  milestones, weekly burn), which is saved as a `PricingModel` with a 20% deposit.
- **Planning and audit:** `GET /api/v1/pricing/planning/catalog` and `POST /api/v1/pricing/planning/quote`
  price a scope without a proposal. The `PLANNING_*` settings tune the catalog.
- **Thunderstaff:** subscription and ROI calculators (`services/pricing/thunderstaff.py`, `roi.py`).
- **Estimation and sliding-rate engines (wired):** the phase-1 estimation engine (`backend/app/estimation/`:
  constants registry, SFP sizing, PDR, uncertainty cone, milestones, repeatability, AI activities) and the
  sliding capacity-rate pricing engine (`backend/app/services/pricing/sliding_rate.py` with `plan/v1_4.yaml`:
  budget, retainer and menu quotes, invoices) run through the engine-run routes, the Engine runs page
  (`frontend/src/EngineRuns.tsx`), the service layer and the MCP tools in
  `mcp-server/proposer_mcp/tools/engines.py` (`run_engines`, `get_engine_run`, `adopt_engine_run`, the offer
  status tools).
- **Sandbox stack:** `scripts/sandbox.sh up|down|status|logs` runs a second compose project, `proposer-est`,
  from the current checkout (or worktree) so estimation work never touches the live stack: backend
  `localhost:8100`, frontend `localhost:5275`, Postgres `localhost:5433`, own volume
  `proposer-est_postgres_data`. It uses `docker-compose.sandbox.yml` over `docker-compose.yml`, points Hermes at an
  unreachable host, and mounts no `.env`. `down` keeps the data; `down --wipe` drops it.

## LLM providers

The writer provider and model come from the active agent config (Agents page) or per request. Providers
are `openai` (the default; seeded configs use `gpt-5.6-sol`), `anthropic`, `deepseek`, `grok`,
`perplexity`, `ollama` and `hermes`. Keys come from the environment or the repo `.env`
(`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...).

**Hermes** is an OpenAI-compatible provider that goes through the single local Hermes gateway. The
"model" is a Hermes profile name, normally `proposal-writer`, and runs record `model_used` as `hermes/<profile>`. The
backend calls `{HERMES_API_BASE}/p/<profile>/v1` with `HERMES_API_KEY` or, failing that, `API_SERVER_KEY`
from the read-only file at `HERMES_API_KEY_FILE`. To check it:

```bash
curl -s 'http://localhost:8000/api/v1/llm/hermes/health?profile=proposal-writer'   # ok: true when gateway and profile answer
```

Install, update and troubleshooting (host or container): [hermes/README.md](hermes/README.md). Gateway topology and history: [docs/hermes-single-gateway-operations.md](docs/hermes-single-gateway-operations.md).

## Adversarial review (one pass)

Every fresh draft gets **one** adversarial review by 16 Hermes reviewers: CEO, CFO, COO and CTO lenses
across `gpt-5.6-sol`, `gpt-6-astra`, `deepseek-v4.1-flash` and `grok-4.6`, one profile each
(`adversary-{role}-{family}`). The consolidated findings go back to the **writer**, which makes **one
master revision** within what Hoyack offers. It applies each finding, declines it as outside the offer
(citing the basis), or marks it `owner_needed`. The revision becomes the finalized draft. Nothing is
re-reviewed.

- The review is triggered by a transactional outbox, and only for fresh writer generations. Edits,
  section regenerations, imports and the revision itself never trigger another review.
- The revision may change only the narrative sections and append to scope limitations (Gov: its narrative
  sections). Pricing and every other key stay byte-identical. A text guard drops edits containing new
  commercial wording or figures.
- The round-1 verdict and score are informational. They never set run status and never block export.
- Export (DOCX, PDF, Markdown, MCP `generate_document`) returns **409** "Automatic review in progress..."
  only while the review is queued, running or revising.
- Before sending, the owner reads the **"New wording to check before sending"** list (the panel in the
  workspace, the Markdown report, `authored_count` in the status). It holds the sentences the writer
  authored rather than kept word for word, because the guard's word lists cannot catch every paraphrase.

Full design: [docs/hermes-adversarial-review-implementation.md](docs/hermes-adversarial-review-implementation.md)
and [docs/hermes-adversarial-review-swarm-spec.md](docs/hermes-adversarial-review-swarm-spec.md).

### Prerequisites

1. The Hermes gateway (`hermes-gateway.service`, user unit) serves the 24 profiles; `python hermes/bootstrap.py --apply` builds them ([hermes/README.md](hermes/README.md)).
2. `~/.hermes/secrets/proposer-ceo-api.env` contains only `API_SERVER_KEY=...`. Compose mounts it at
   `/run/secrets/hermes.env`, and the reviewers use the same key.
3. The **nonsecret reviewer manifest** `~/.hermes/proposer-manifest/review-profiles.json`. Compose mounts its
   directory read-only at `/run/hermes-manifest` (never the file: each refresh replaces the file atomically, and a
   file bind mount would keep serving the old one). The directory **must exist before `docker compose up`**
   (`bootstrap.py --apply` creates it); if it is missing, Docker creates it root-owned and empty and every
   preflight fails. Preflight and
   every reviewer call reject a manifest older than 24 hours, and the manifest's `--context-tokens` must
   be at least the panel's `context_window_tokens`.
4. The systemd user timer `proposer-review-manifest.timer` (`~/.config/systemd/user`, not in the repo)
   refreshes the manifest every 6 hours. It runs
   `backend/scripts/verify_adversarial_profiles.py --context-tokens 262144 --output ~/.hermes/proposer-manifest/review-profiles.json`
   with the Python the bootstrap was run with. The directory mount lets the running container see each
   refresh.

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
can start one manually. The deployed configuration is `enabled: true`, `context_window_tokens: 262144`,
`max_packet_bytes: 300000`, `token_budget: 3000000` and `concurrency: 8`, with `master_revision: true` and
one shot per reviewer. Its time budgets are stored in the row: `revision_timeout_seconds: 1800` (at most
3600) and `max_duration_seconds: 5400` are the defaults for a fresh install, and the deployed row is set
to them at the Phase A deploy (GET, edit, PUT); before that it holds 900 and 3600. A changed default never
changes a stored row. `max_rounds` is legacy and ignored.

### Monitoring and operations

```bash
curl -s "$API/proposals/<proposal_id>/automatic-review"          # optional ?run_id=<writer_run_id>
curl -s "$API/proposals/<proposal_id>/adversarial-reviews/<panel_id>/report"   # Markdown report
```

The status endpoint returns `status`/`terminal` (`draft_running`, `queued`, `running` and `revising` are
in progress), the informational `verdict`/`score`, coverage, `revision_status` (`not_needed`, `applied`,
`no_applicable_changes`, `failed`, `skipped`), `finalized_run_id`, decision counts and the `owner_needed`
list. A review plus revision usually takes 15–30 minutes at concurrency 8 (17–26 minutes in the
2026-10-23 test pool); the master revision alone may take up to 30 minutes, inside the panel's 90-minute
budget. When a panel gets zero valid reviews (gateway down, stale manifest), it ends `failed`, the base
draft stays final and export is not blocked; the owner can start the review again manually.

**Never rebuild or restart the backend while a panel is `queued`, `running` or `revising`.** Interrupted
calls quarantine their reviewer profiles. Check first:

```bash
docker compose exec db psql -U proposer -d proposer -c "select status, count(*) from reviewpanel group by status"
```

Once you have confirmed upstream is idle, release a quarantined profile:
`docker compose exec backend python scripts/recover_adversarial_profile.py --profile adversary-ceo-sol --reason '...' --confirm-upstream-idle`.

## Documents and contracts

`/proposals/{id}/documents/docx`, `/pdf` and `/markdown` render the latest draft, and
`/documents/preview` renders HTML. PDF uses headless Chromium, which is installed in the backend image.
Files land in `backend/generated_documents`, and client logos in `backend/client_assets`. The Hoyack logo
comes from `assets/`.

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

MSA templates are Markdown files in `docs/` (default `MSA-2024.md`), managed through `/msa-templates`. An
`msa_template` of blank or `none` drops the MSA. In Docker, `docs/` is mounted read-only at `/docs`, so
add or edit MSA files on the host.

## MCP server

`mcp-server/` provides 43 tools over stdio. They cover clients, campaigns, agent configs and proposals;
the interview and Fireflies (`list_meetings`, `import_meeting_to_proposal`); authoring
(`write_proposal_from_input`, `write_proposal`, `get_latest_draft`, `update_draft`, `update_gov_draft`,
`regenerate_section`, cross-examination and pain chain); planning (`get_planning_catalog`,
`quote_planning_scope`); documents (`generate_document`, `get_document_download_url`, ...); MSA templates;
and review: `get_review_status(proposal_id, run_id=None)` and `get_review_report(proposal_id, panel_id)`.

```bash
cd mcp-server && python -m venv .venv && .venv/bin/pip install -e .
claude mcp add proposer --env PROPOSER_API_BASE=http://localhost:8000/api/v1 -- "$PWD/.venv/bin/proposer-mcp"
```

`PROPOSER_API_TIMEOUT` defaults to 600 s. The server's built-in instructions set the review protocol for
agents. After writing, poll `get_review_status` until `terminal`, then call `get_latest_draft`. Do not
edit while the review runs, because an edit stops the revision. Have the owner read the new wording when
`authored_count > 0`. The Hermes `ceo` profile drives Proposer through this server: Proposer prices and
`ceo` writes narrative. Details: [mcp-server/README.md](mcp-server/README.md).

## Running and deploying

Run Docker only from **this checkout** (`/home/hoyack/work/proposer`, compose project `proposer`). It
holds `.env`, `assets/` and the Postgres volume. Running compose from another worktree creates a separate
project with an empty database, and a missing `./.env` becomes a directory.

The repo `.env` is gitignored and mounted read-only at `/app/.env`. It holds the provider keys and
`FIREFLIES_API_KEY`. Compose also reads it for interpolation: `POSTGRES_DB`/`USER`/`PASSWORD`/`PORT`,
`HERMES_API_BASE` (default `http://host.docker.internal:8642`), `HERMES_PROFILE` (default `proposal-writer`),
`HERMES_ENV_FILE` and `HERMES_REVIEW_MANIFEST_DIR` (host paths of the mounted key file and manifest directory),
`HERMES_REQUIRE_ATTESTATION` (default `true`).

Other backend settings (`backend/app/core/config.py`, set as env vars):

| Variable | Default |
|---|---|
| `DATABASE_URL` | `sqlite:///./proposer.db`; compose sets Postgres |
| `PROPOSAL_WRITER_MODEL`, `PROPOSAL_WRITER_REASONING_EFFORT` | `gpt-5.6-sol`, `medium` |
| `HERMES_API_KEY_FILE`, `HERMES_MODEL_ALIAS`, `HERMES_TIMEOUT_SECONDS` | `/run/secrets/hermes.env`, `hermes-agent`, `1800` |
| `GOV_SECTION_WORKERS`, `GOV_SECTION_REASONING_EFFORT` | `4` (1-8 sections written at once), `high` (sent to the gateway for the Gov outline and section calls; empty = each profile's own effort) |
| `HERMES_REVIEW_MANIFEST_FILE` | `/run/hermes-manifest/review-profiles.json` |
| `ADVERSARIAL_WORKER_ENABLED` | `true` (set `false` for API-only processes) |
| `WRITE_WORKER_ENABLED` | `true`: the write worker runs background writes (`?background=true`); set `false` for API-only processes |
| `PIPELINE_CONCURRENCY` | `1`: how many background writes, and how many review panels, run at once (each counted separately; an owner-answer pass counts as a panel). `1` is the old one-at-a-time behaviour. Neither worker starts new work while a model rotation request is queued. Each panel runs up to 8 reviewers at once, so the Hermes gateway's `gateway.api_server.max_concurrent_runs` (declared in `hermes/profiles.yaml`, 32) must cover 8 × this value plus writers; a reviewer that meets the cap's HTTP 429 waits up to 300 s before failing |
| `PLANNING_EFFICIENCY_FACTOR`, `PLANNING_SPRINT_HOURS`, `PLANNING_POC_FLOOR_HOURS`, `PLANNING_MAX_HOURS` | `5.0`, `100`, `16`, `1000` |
| `GENERATED_DOCUMENTS_DIR`, `CLIENT_ASSETS_DIR`, `CORS_ORIGIN_REGEX` | set by compose |

Source is copied into the images at build time, so every code change needs a rebuild. Tag the current
images for rollback first (existing tags look like `before-onepass-20261012`):

```bash
cd /home/hoyack/work/proposer
test -f .env && test -f ~/.hermes/secrets/proposer-ceo-api.env && test -f ~/.hermes/proposer-manifest/review-profiles.json
docker tag proposer-backend:latest proposer-backend:before-<change>-<yyyymmdd>
docker tag proposer-frontend:latest proposer-frontend:before-<change>-<yyyymmdd>
docker compose up -d --build backend frontend
curl -s http://localhost:8000/health
docker compose exec backend ls -l /run/hermes-manifest/review-profiles.json   # must be a regular file
```

Rollback: retag the saved images as `latest` and run `docker compose up -d --no-build --force-recreate backend frontend`.
Startup only adds schema, so tables and columns added by the newer build stay in place.

Backend `http://localhost:8000`, frontend `http://localhost:5175`. Without Docker, run
`pip install -e ".[dev]" && uvicorn app.main:app --reload` in `backend/` (SQLite unless `DATABASE_URL` is
set) and `npm install && npm run dev` in `frontend/`.

## Tests

```bash
(cd backend && ~/anaconda3/envs/proposer/bin/python -m pytest -q -p no:cacheprovider)   # host conda env "proposer"
(cd frontend && npm run build)                                                        # tsc type-check + Vite build
(cd mcp-server && .venv/bin/python -m pytest -q)                                      # needs .venv/bin/pip install -e ".[dev]"
```

**Running the checks.** `scripts/check.sh` is the merge gate: it builds the `test` stage of the backend
image and runs every suite (backend including the `pipeline` end-to-end scenarios, MCP, frontend build,
and the Playwright `smoke` test) in Docker against a throwaway Postgres, so a clean checkout needs only
Docker. `scripts/check.sh --host` runs the same suites on the host conda env (`PYTHON` picks the interpreter,
e.g. `PYTHON=~/anaconda3/envs/proposer/bin/python scripts/check.sh --host`); the smoke runs there only
when playwright and `frontend/dist` are present, and skips otherwise. For the quickest backend loop use
`pytest -m "not pipeline and not smoke"` in `backend/`. `scripts/install-hooks.sh` installs a pre-push hook
that runs the gate (`git push --no-verify` skips it), and CI runs the same Docker gate. `python backend/scripts/live_smoke.py` is a budgeted
real-Hermes smoke of the running stack (exit 0 ok, 1 refused or failed call, 2 stack unhealthy, 3 review
timeout, 4 export error, 5 review ended without a completed 16-reviewer panel) and appends a line to `docs/ops/live-smoke-log.md`; run it before any deploy that
changes the writer, the review, the Hermes client, prompts or profiles.

The backend suite (3,544 tests collected as of 2026-10-22, about 3 minutes) uses SQLite fixtures and needs no
Postgres, except `tests/pipeline/test_migrations.py`, which runs on Postgres only and needs
`PIPELINE_DATABASE_URL` (it skips without it; `scripts/check.sh` supplies one); 9 of those tests skip on a checkout without the gitignored LMI mechanics files under `docs/`.
The count includes the `pipeline` and `smoke` tests. The gate runs the form
`python -m pytest -q --deselect tests/test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references`:
on a host where `chromium` resolves to the snap build, the deselected Gov PDF table-of-contents test
fails because snap Chromium's `/tmp` is private, so the PDF never appears where pytest expects it. With
`/snap/bin` off `PATH` (so a non-snap Chrome is used), the test passes.

`backend/scripts/test.sh` runs pytest via `docker compose run` of the backend service. It runs **as
root**, with `backend/` bind-mounted **writable** at `/src`, so root-owned cache files can land in your
tree. It also inherits the service's `DATABASE_URL`, which points at the live Postgres. Prefer the host
command.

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

CI (`.github/workflows/ci.yml`, on push and PR) installs the backend and imports the app, then installs
and builds the frontend. It does not run pytest.

## Migrations

Alembic owns the Postgres schema; `docs/schema.md` describes the tables, delete semantics and the workflow. From the
repository root, with `DATABASE_URL` naming a Postgres:

```bash
alembic -c backend/alembic.ini upgrade head                          # the app does this at startup
alembic -c backend/alembic.ini current
alembic -c backend/alembic.ini revision --autogenerate -m "..."      # then read the revision it writes
```

The old one-off SQLite-to-Postgres copy script is retired; git history keeps it. Never commit `backend/proposer.db`.

## Repository conventions

`docs/`, `assets/`, `inputs/`, `outputs/`, `temp/`, generated documents, client assets and `*.db` are
gitignored. `docs/` holds the MSA templates and local specs. Only five docs are committed (force-added):
`gov-proposal-template-spec.md`, `gov-template-validation.md`, `hermes-adversarial-review-swarm-spec.md`,
`hermes-adversarial-review-implementation.md` and `hermes-single-gateway-operations.md`. To commit a new
doc there, use `git add -f`.
