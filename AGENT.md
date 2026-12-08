# AGENT.md

> **Status, 2026-11-11.** This is the founding brief from the first commit. The product intent, the proposal
> philosophy, the pricing formulas, the quality bar and the non-negotiables still hold. The sections that describe
> the implementation (stack, module layout, API, background work, tables, environment, commands) were rewritten on
> 2026-11-11 to match what was built. [README.md](README.md) is the current reference and wins where the two differ;
> [hermes/README.md](hermes/README.md) covers the model harness and [mcp-server/README.md](mcp-server/README.md) the
> MCP tools.

## Project Name

Hoyack Proposal Writing System

## Purpose

This project is an AI-assisted proposal writing system for Hoyack LLC.

The system helps generate high-quality client proposals by combining:

- Brandon Cross's standard proposal discovery questions
- The Pain Chain Method
- Value-based pricing analysis
- Time-and-materials sprint pricing
- Transcript analysis
- Direct Hermes model calls (hermes_client chat_text / chat_json) and fixed persona+task sequences (app/services/llm_tasks.py)
- FastAPI full-stack project architecture
- DOCX/PDF proposal generation
- Hoyack-style executive summaries and MSA-ready outputs

The system should not simply generate generic proposals. It should preserve discovery evidence, challenge assumptions, identify business pain, determine pricing logic, and generate a proposal in Brandon's direct, founder-led style.

---

## Technology Baseline

The project started from the FastAPI Full Stack Project Generator pattern and kept only part of it.

Core stack, as built:

- FastAPI on Python 3.12, SQLModel, Pydantic, Alembic migrations
- PostgreSQL 16 in Docker (the unit tests use SQLite)
- React 18, TypeScript, Chakra UI, TanStack Query, React Router, Vite
- Docker and Docker Compose
- GitHub Actions, running the same Docker merge gate as `scripts/check.sh`

AI and proposal-specific stack, as built:

- The Hermes gateway is the only path to a language model. Every call goes through `hermes_client`
  (`chat_text` / `chat_json`) to a role's Hermes profile. CrewAI was removed and must not be reintroduced, and there
  is no direct provider key or fallback.
- python-docx for DOCX; headless Chromium for PDF
- Comfy Cloud for cover art, Fireflies for meeting import, the Conch service for transcription (off by default)
- A FastMCP stdio server (`mcp-server/`) over the REST API
- Generated documents, client assets and the Conch upload spool are files on local bind mounts

In the original brief but never built, so do not assume them: TanStack Router, pgvector, Traefik, JWT
authentication and user accounts (this is a single-workspace app with no login), LiteLLM, Redis, Dramatiq or Celery
(background work runs on worker threads over database queues, see "Background Job Pattern"), docxtpl, WeasyPrint or
LibreOffice, and S3 storage.

---

## System Concept

The system supports two primary proposal creation workflows.

### 1. Interactive Interrogation Mode

The system asks Brandon questions one at a time.

The standard questions are:

```text
Overview
What do you need to accomplish?
What are you using to do this today?
Why do you need to do this?

The Issues You Face
What is your pain?
Where are the problems?

Solutions that Define Success
What will it take to solve the problem?
How will this solve the problem?
What are the alternatives including comparisons and trade offs?
How much would any of these solutions cost?

Executive Summary
What did we talk about?
Why should you do any of this?
```

The system should ask one question at a time, store the answers, and ask follow-up questions when answers are vague or missing measurable business value.

### 2. Transcript Analysis Mode

The user can upload or paste a meeting transcript.

The system should:

1. Extract answers to the standard proposal questions.
2. Identify client pain.
3. Identify current workflow.
4. Identify desired outcome.
5. Identify budget, urgency, and stakeholder signals.
6. Flag missing information.
7. Cross-examine the extracted facts.
8. Build the pain chain.
9. Research the client, industry, and technical context.
10. Recommend scope and pricing.
11. Generate the proposal draft.

---

## Proposal Philosophy

This system should write proposals that are:

- Clear
- Practical
- Founder-led
- Consultative
- Business-outcome driven
- Connected to the client's pain
- Honest about uncertainty
- Specific about scope
- Specific about pricing
- Written in Brandon Cross's voice

Avoid generic sales language.

Do not write vague claims like:

> This will improve efficiency.

Prefer specific cause-and-effect language:

> This reduces duplicated CSR data entry by allowing the job information to be captured once, validated, and pushed into QuickBooks and the scheduling calendar automatically.

---

## Required Proposal Structure

Generated proposals should generally follow this structure:

1. Cover Page
2. Table of Contents
3. Document Version History
4. Overview
5. The Issues You Face
6. Solutions that Define Success
7. Scope
8. Pricing
9. Executive Summary
10. Master Services Agreement

The Executive Summary should be a personalized message from Brandon Cross to the client.

---

## Executive Summary Style

The executive summary should:

1. Address the client by first name when known.
2. Thank the client for the opportunity.
3. Summarize what was discussed.
4. Identify the root cause of the project.
5. Explain the expected outcome.
6. Explain why Hoyack is a good fit.
7. Give the next step:
   - approve proposal
   - receive invoice for deposit
   - schedule kickoff
   - begin execution
8. Close with Brandon's signature.

Example structure:

```text
[Client First Name],

Thank you for the opportunity to provide this proposal.

After reviewing what we discussed, the core issue appears to be [root cause]. Today, your team is using [current process], which creates [pain]. The result is [business consequence].

To solve this, I recommend [solution summary]. This gives us a practical path to [desired outcome] without forcing your team to completely change how they work overnight.

The first phase of this project is focused on [phase outcome]. Once that is working, we can evaluate the next set of automations or features based on what we learn during implementation.

To get started, I would send over an invoice for the project deposit and schedule a kickoff meeting with your team. From there, we would collect the required access, finalize the workflow details, and begin execution.

I appreciate the opportunity to work with you on this. I believe this is a strong fit for the kind of work we do, and I am confident we can help you move this forward.

-Brandon Cross
Founder, Hoyack LLC
```

---

## Agent Architecture

Model calls go straight through `hermes_client` (`chat_text` / `chat_json`); `app/services/llm_tasks.py` runs fixed persona+task sequences. CrewAI has been removed and must not be reintroduced. Each agent should have a specific job. Avoid building one giant agent that does everything.

The agents below describe jobs. In the running system each model step belongs to a role (`app/services/llm_roles.py`), and each role runs on its own Hermes profile declared in `hermes/profiles.yaml`: estimator, pricing, writer, sizer, gov, revision, auditor, layout, art and judge, plus the 16 adversarial reviewers. The role table is in [hermes/README.md](hermes/README.md). Document generation is deterministic code (`document_service.py`, `gov_document_service.py`), not a model call.

### Interrogator Agent

Purpose:

Conducts the interactive discovery process.

Responsibilities:

- Ask one question at a time.
- Follow the standard proposal question set.
- Ask follow-up questions when answers are vague.
- Push for measurable pain.
- Push for operational details.
- Push for value indicators.
- Store answers in the proposal Q&A model.

Important behavior:

If an answer is vague, ask for clarification before moving on.

Example:

```text
Where does the spreadsheet process break down the most: duplicated entry, missing data, delayed handoffs, reporting, or something else?
```

---

### Transcript Extractor Agent

Purpose:

Extracts structured proposal data from meeting transcripts.

Responsibilities:

- Extract answers to Brandon's standard questions.
- Identify direct client quotes.
- Separate facts from assumptions.
- Identify missing answers.
- Extract pain statements.
- Extract budget clues.
- Extract urgency signals.
- Extract stakeholder concerns.
- Create the initial Q&A record.

Output should be structured JSON.

---

### Cross-Examiner Agent

Purpose:

Challenges the discovery record.

Responsibilities:

- Identify contradictions.
- Identify vague claims.
- Identify unsupported assumptions.
- Identify missing financial information.
- Identify missing scope information.
- Identify deal risks.
- Generate follow-up questions.
- Assign confidence scores.

This agent should be skeptical.

It should not rewrite the proposal. It should improve the quality of the facts.

---

### Pain Chain Analyst Agent

Purpose:

Applies the Pain Chain Method.

Responsibilities:

Identify and structure:

- Surface pain
- Operational pain
- Financial pain
- Strategic pain
- Emotional pain
- Decision pain
- Root cause
- Pain-to-solution mapping

The pain chain should connect the client's daily operational frustration to the business reason they should approve the project.

---

### Deep Research Agent

Purpose:

Researches the client, industry, competitors, technology options, and alternative approaches.

Responsibilities:

- Research the client company when a website or company name is available.
- Research the industry context.
- Identify relevant software or technology options.
- Identify alternative approaches.
- Identify risks.
- Identify pricing benchmarks when available.
- Create a concise research conclusion.

This agent should produce useful research, not filler.

---

### Scope Writer Agent

Purpose:

Turns the pain analysis and research conclusions into a proposed scope.

Responsibilities:

- Define the recommended project outcome.
- Define included work.
- Define excluded work.
- Define milestones.
- Define deliverables.
- Define dependencies.
- Define client responsibilities.
- Define acceptance criteria.
- Connect scope directly to pain.

The scope should be practical and sellable.

---

### Pricing Strategist Agent

Purpose:

Determines the correct pricing strategy.

Responsibilities:

- Select a pricing model.
- Calculate total project budget.
- Calculate deposit.
- Calculate weekly burn.
- Calculate project duration.
- Identify the smallest sellable number.
- Explain why the pricing makes sense.
- Compare T&M versus value pricing when useful.

Supported pricing models:

1. T&M Sprint Block Model
2. Labor Value Pricing Model
3. Lost Opportunity Cost Model
4. Revenue Enablement Model
5. Risk Reduction Model
6. Strategic Data Value Model
7. Hybrid Pricing Model

---

### Proposal Writer Agent

Purpose:

Writes the final proposal draft.

Responsibilities:

- Use the approved proposal structure.
- Write in Brandon's voice.
- Avoid sounding like generic AI.
- Use the Q&A, pain chain, scope, research, and pricing outputs.
- Write concise sections.
- Preserve uncertainty where appropriate.
- Generate a strong executive summary.
- Do not invent facts.
- Do not invent prices.
- Do not invent client details.

---

### Document Generator Agent

Purpose:

Generates DOCX and PDF files.

Responsibilities:

- Use Hoyack proposal templates.
- Insert proposal content into the correct sections.
- Attach or append the standard MSA.
- Export DOCX.
- Export PDF.
- Save generated documents.
- Track document versions.

This agent should not change proposal meaning. It should only format and package approved content.

---

## Pricing Logic

These are the per-proposal calculators (`/proposals/{id}/pricing/...`) and they are unchanged. Two pricing paths
were added later and are described in README.md under "Pricing": the fixed-price planning catalog, and the estimation engines with the sliding capacity rate.

### Standard Hourly Rate

```text
$125/hour
```

### T&M Sprint Block Model

This is the default when value cannot be cleanly measured.

A standard two-week sprint is:

```text
80 development hours + 20 management overhead hours = 100 hours
```

At $125/hour:

```text
100 hours × $125/hour = $12,500
```

Use this model when:

- Scope is uncertain.
- Architecture is unknown.
- Integrations are complex.
- The client wants iterative development.
- The project may need multiple phases.
- AI assistance may help but cannot be reliably estimated up front.

---

### Labor Value Pricing Model

Use this when the project reduces labor effort.

Inputs:

- Employees impacted
- Average hourly labor cost
- Hours saved per employee per week
- Weeks per year
- Realization confidence
- Value capture percentage

Formula:

```text
Annual Gross Labor Value =
employees_impacted × average_hourly_cost × hours_saved_per_employee_per_week × 52
```

```text
Realistic Annual Value =
Annual Gross Labor Value × realization_confidence
```

```text
Project Price =
Realistic Annual Value × value_capture_percentage
```

This model works well for automation pipelines, back-office workflows, redundant data entry, and operational bottlenecks.

---

### Lost Opportunity Cost Model

Use this when the client avoids hiring additional people to scale.

Inputs:

- Avoided hires
- Fully loaded annual cost per hire
- Recruiting cost
- Training cost
- Management overhead
- Value capture percentage

Formula:

```text
Avoided Cost =
fully_loaded_annual_cost + recruiting_cost + training_cost + management_overhead
```

```text
Project Price =
Avoided Cost × value_capture_percentage
```

---

### Revenue Enablement Model

Use this when the system helps the client win more deals, close faster, or increase throughput.

Inputs:

- Additional deals per month
- Average gross profit per deal
- Months
- Confidence
- Value capture percentage

Formula:

```text
Annual Revenue Value =
additional_deals_per_month × average_gross_profit_per_deal × 12
```

```text
Realistic Value =
Annual Revenue Value × confidence
```

```text
Project Price =
Realistic Value × value_capture_percentage
```

---

### Risk Reduction Model

Use this when the project reduces errors, compliance exposure, audit risk, rework, or quality problems.

Inputs:

- Estimated annual error cost
- Risk reduction percentage
- Confidence
- Value capture percentage

Formula:

```text
Reduced Risk Value =
estimated_annual_error_cost × risk_reduction_percentage × confidence
```

```text
Project Price =
Reduced Risk Value × value_capture_percentage
```

---

### Strategic Data Value Model

Use this when the project provides strategic data, scraping, enrichment, ETL, or AI training data.

Inputs:

- Current vendor cost
- Replacement cost
- Annual savings
- Strategic multiplier
- Value capture percentage

Formula:

```text
Strategic Value =
annual_savings × strategic_multiplier
```

```text
Project Price =
Strategic Value × value_capture_percentage
```

---

## Proposal Data Model

Each proposal should preserve the full decision path.

The JSON below is the conceptual shape from the brief. The stored form is relational (see "Database Tables"): the
discovery record, analyses, pricing models, drafts and generated documents are separate tables keyed by proposal,
and every draft is an `AgentRun`.

Conceptual top-level proposal structure:

```json
{
  "proposal_id": "uuid",
  "client": {
    "company_name": "",
    "contact_name": "",
    "contact_title": "",
    "industry": "",
    "website": "",
    "location": "",
    "known_context": ""
  },
  "project": {
    "project_name": "",
    "proposal_title": "",
    "version": "1.0",
    "prepared_by": "Brandon Cross",
    "company": "Hoyack LLC",
    "status": "draft"
  },
  "source_inputs": {
    "input_mode": "interactive | transcript | hybrid",
    "meeting_transcript": "",
    "uploaded_files": [],
    "notes": "",
    "urls": []
  },
  "original_qa": {
    "overview": {
      "what_need_to_accomplish": "",
      "what_using_today": "",
      "why_need_this": ""
    },
    "issues_you_face": {
      "what_is_your_pain": "",
      "where_are_the_problems": ""
    },
    "solutions_that_define_success": {
      "what_will_it_take": "",
      "how_will_this_solve": "",
      "alternatives_tradeoffs": "",
      "solution_costs": ""
    },
    "executive_summary_inputs": {
      "what_did_we_talk_about": "",
      "why_should_you_do_this": ""
    }
  },
  "cross_examination": {
    "inconsistencies": [],
    "missing_information": [],
    "assumptions": [],
    "risks": [],
    "clarifying_questions": [],
    "confidence_score": 0
  },
  "pain_chain_analysis": {
    "surface_pain": [],
    "operational_pain": [],
    "financial_pain": [],
    "strategic_pain": [],
    "emotional_pain": [],
    "decision_pain": [],
    "root_causes": [],
    "pain_to_solution_map": []
  },
  "post_examination_analysis": {
    "summary_of_findings": "",
    "proposal_angle": "",
    "recommended_scope": "",
    "recommended_pricing_model": "",
    "deal_risk": "",
    "sales_notes": ""
  },
  "deep_research": {
    "industry_context": "",
    "company_context": "",
    "competitive_context": "",
    "technology_context": "",
    "relevant_benchmarks": [],
    "research_conclusions": []
  },
  "scope": {
    "core_outcome": "",
    "included_work": [],
    "excluded_work": [],
    "milestones": [],
    "deliverables": [],
    "dependencies": [],
    "client_responsibilities": [],
    "acceptance_criteria": []
  },
  "pricing": {
    "pricing_model": "t_and_m | labor_value_pricing | lost_opportunity | fixed_scope | hybrid",
    "hourly_rate": 125,
    "deposit": 0,
    "total_project_budget": 0,
    "weekly_burn": 0,
    "timeline_weeks": 0,
    "phases": [],
    "value_analysis": {}
  },
  "proposal_document": {
    "overview": "",
    "issues_you_face": "",
    "solutions_that_define_success": "",
    "pricing": "",
    "executive_summary": "",
    "msa": ""
  },
  "audit": {
    "created_at": "",
    "updated_at": "",
    "created_by": "",
    "agent_runs": []
  }
}
```

---

## Backend Module Structure

The backend as built (2026-11-11; list the directories for the full set):

```text
backend/
  alembic/versions/         0001 to 0035: the Postgres schema, upgraded in process at startup
  scripts/                  operations and validation scripts (live_smoke.py, render_samples.py, seed_offerings.py, ...)
  tests/                    unit tests, plus pipeline/ (end to end, fake gateway), smoke/ (Playwright), layout/, golden/
  app/
    main.py                 the FastAPI app and the lifespan that starts the worker threads
    api/routes/             one module per resource: proposals, clients, campaigns, offerings, agents (writes, drafts),
                            interviews, transcripts, recordings, proposal_sources, integrations (Fireflies), conch,
                            imports, pricing, planning_pricing, planning_documents, engine_runs, estimate_baselines,
                            estimate_checks, estimate_comparisons, adversarial, documents, layout, visuals,
                            msa_templates, agent_configs, company_profile, llm, model_bindings, dashboard, assets
    core/                   config.py (settings), db.py (engine, init_db, Alembic upgrade), logging.py
    models/                 SQLModel tables
    schemas/                Pydantic request and response models
    estimation/             the estimation engines: engine/ (sizing, PDR, uncertainty, milestones, activities, AI),
                            methods/, ai/, risk/, compute/, evidence/, policy/, constants/ (YAML), trace.py
    offer_templates/        commercial templates, pure (no database, settings or clock): contracts, registry, shared/
                            (rounding, margins, tiers, quantities, dependencies, commitments, adjustments),
                            managed_services/ (template, config, validation, workload, quote, risk, discovery, samples/)
    services/
      offer_templates/      database work for commercial templates: lifecycle, costs, labor_roles, samples, quoting
      hermes_client.py, llm_roles.py, llm_tasks.py, llm_ledger.py, llm_status.py, llm_in_flight.py
      model_bindings.py, model_rotation.py
      proposal_writer_service.py, gov_writer_service.py, planning_writer_service.py, write_jobs.py
      document_service.py, gov_document_service.py, design_tokens.py, docx_theme.py, document_profiles.py
      offerings.py, offering_binding.py, offering_planning_chain.py, offering_letter.py
      proposal_sources.py, proposal_definition.py, conch_*.py, fireflies_service.py, import_*.py
      adversarial/          the review: dispatch, packet, transport, worker, revision, answers, clusters, report
      variants/             the hoyack writer variant and the retired-variant guard
      pricing/              planning.py, sliding_rate.py, plan/ (YAML)
      engine_runs/, estimation_evidence/    engine runs, baselines, checks, comparisons, replay, audit
      planning_documents/   catalog, generation, rendering (Markdown, OpenAPI, ERD, Jira CSV)
      charts/, layout/, export_check/, visuals/
    charts_static/          the chart scripts the PDF and preview embed
    data/hoyack_offerings.json    the seed for scripts/seed_offerings.py
```

There is no `security.py`, no `workers/` package and no `templates/` directory. `app/agents/crew.py` is a leftover
placeholder from before CrewAI was removed; nothing imports it.

---

## Frontend Module Structure

The frontend as built is flat. `frontend/src/routes/` and `components/` exist but are empty:

```text
frontend/src/
  main.tsx                  the app shell, the router and most views (dashboard, proposals, the proposal workspace,
                            clients, campaigns, contracts, agents, settings, company profile)
  api/client.ts             the one typed API client and its types
  AdversarialReview.tsx     the review panel in the workspace
  GovProposal.tsx           the Gov draft editor
  VisualsPanel.tsx          cover art candidates and picks
  ExportCheck.tsx           the export check findings
  MeetingRecordings.tsx, ProposalSources.tsx    Conch recordings and proposal sources
  PlanningDocuments.tsx     planning document drafts
  EngineRuns.tsx, EngineCalculations.tsx, EngineChecks.tsx, EngineCoverage.tsx, EngineScenarios.tsx
  StoryPointPricing.tsx, CommercialTerms.tsx
  ModelPresets.tsx, ModelsReview.tsx    model presets and per-role model rotation (Settings)
  *.test.tsx                Vitest component tests beside the components
```

Routes (React Router, in `main.tsx`): `/dashboard`, `/proposals`, `/proposals/:proposalId`, `/clients`, `/campaigns`,
`/contracts`, `/agents`, `/settings`, `/profile`. There is no login route.

---

## API Design

Use REST-style endpoints under:

```text
/api/v1
```

The endpoints below are the original core and still exist. Many more were added (offerings, planning documents,
engine runs and estimate baselines, the adversarial review, visuals, layout, recordings and sources, model presets
and rotation, the LLM ledger). `backend/app/api/routes/` is the source of truth, and the running backend serves the
full list at `/docs`.

### Clients

```http
POST /api/v1/clients
GET /api/v1/clients
GET /api/v1/clients/{client_id}
PATCH /api/v1/clients/{client_id}
```

### Proposals

```http
POST /api/v1/proposals
GET /api/v1/proposals
GET /api/v1/proposals/{proposal_id}
PATCH /api/v1/proposals/{proposal_id}
```

### Interactive Interview

```http
POST /api/v1/proposals/{proposal_id}/interview/start
POST /api/v1/proposals/{proposal_id}/interview/answer
GET /api/v1/proposals/{proposal_id}/interview/status
```

### Transcripts

```http
POST /api/v1/proposals/{proposal_id}/transcripts
POST /api/v1/proposals/{proposal_id}/transcripts/analyze
GET /api/v1/proposals/{proposal_id}/transcripts/{transcript_id}
```

### Agents

```http
POST /api/v1/proposals/{proposal_id}/agents/cross-examine
POST /api/v1/proposals/{proposal_id}/agents/pain-chain
POST /api/v1/proposals/{proposal_id}/agents/research
POST /api/v1/proposals/{proposal_id}/agents/scope
POST /api/v1/proposals/{proposal_id}/agents/pricing
POST /api/v1/proposals/{proposal_id}/agents/write-proposal
POST /api/v1/proposals/{proposal_id}/agents/write-from-input
GET /api/v1/proposals/{proposal_id}/agents/write-jobs/{job_id}
GET /api/v1/proposals/{proposal_id}/agents/runs
PATCH /api/v1/proposals/{proposal_id}/agents/draft
POST /api/v1/proposals/{proposal_id}/agents/draft/regenerate-section
```

### Pricing

```http
POST /api/v1/proposals/{proposal_id}/pricing/t-and-m
POST /api/v1/proposals/{proposal_id}/pricing/labor-value
POST /api/v1/proposals/{proposal_id}/pricing/lost-opportunity
POST /api/v1/proposals/{proposal_id}/pricing/revenue-enablement
POST /api/v1/proposals/{proposal_id}/pricing/risk-reduction
POST /api/v1/proposals/{proposal_id}/pricing/strategic-data-value
POST /api/v1/proposals/{proposal_id}/pricing/planning
GET /api/v1/proposals/{proposal_id}/pricing
```

### Documents

```http
POST /api/v1/proposals/{proposal_id}/documents/docx
POST /api/v1/proposals/{proposal_id}/documents/pdf
POST /api/v1/proposals/{proposal_id}/documents/markdown
POST /api/v1/proposals/{proposal_id}/documents/check
GET /api/v1/proposals/{proposal_id}/documents/preview
GET /api/v1/proposals/{proposal_id}/documents
```

### Commercial templates

A commercial template is a priced structure an offering follows (first: `managed_services`). A templated offering is an
existing offering (a `campaign` row of kind `offering`) plus one `offering_commercial` row; offerings without it are
legacy and unchanged. Naming: "offer" alone means the engine offer, so code says **offering**, the concept is a
**commercial template** (`commercial_template`, route segment `offering-templates`, package `offer_templates`), and
`template_key` stays the draft document template. Published content is an immutable `offering_version`; costs live in
append-only `catalog_cost_version` rows and in `labor_role`.

`app/offer_templates/` is pure: no database, settings or clock. `app/services/offer_templates/` does the database work
and resolves costs into the snapshot the calculators take. Routes are in `app/api/routes/offering_templates.py`,
`labor_roles.py` and additions to `offerings.py` and `catalog.py`; `campaigns.py` refuses to delete a campaign that has
a commercial row or a published version (409 `offering_has_commercial`) and to activate an unpublished templated
offering (409 `offering_not_published`); the seventeen MCP tools are in
`mcp-server/proposer_mcp/tools/offer_templates.py`. All of it answers 404 unless `OFFER_TEMPLATES_ENABLED` is true.
README.md, Commercial templates, is the reference; the design record is `docs/offer-template-system-design-record.md`.

---

## Background Job Pattern

Do not run long AI tasks directly inside API request/response cycles.

Use this pattern:

1. User triggers an action in the frontend.
2. FastAPI creates an `agent_run` record.
3. FastAPI queues a background job.
4. Worker runs the task through `hermes_client` (or an `llm_tasks` sequence).
5. Agent output is stored in PostgreSQL.
6. Frontend polls for job status or uses real-time updates.
7. User reviews and approves the result.

As built, there is no Redis, Celery or Dramatiq. The queues are database tables, and daemon threads started in the
FastAPI lifespan (`backend/app/main.py`) drain them:

| Thread | Work | Switch |
|---|---|---|
| `write-worker` | Background proposal writes and planning-document generation (`WriteJob`) | `WRITE_WORKER_ENABLED` |
| `adversarial-worker` | The review outbox, review panels, the master revision and owner-answer passes | `ADVERSARIAL_WORKER_ENABLED` |
| `layout-worker` | Layout kits for the PDF export, one at a time | `ADVERSARIAL_WORKER_ENABLED` |
| `visuals-worker` | Cover art generation and the cover judge | `VISUALS_WORKER_ENABLED` |
| `conch-inbox-worker` | Imports transcripts after a Conch callback | `CONCH_ENABLED` and `CONCH_INBOX_WORKER_ENABLED` |

`PIPELINE_CONCURRENCY` bounds how many writes and how many review panels run at once. Within that bound one write runs
at a time per member (`write_jobs.claim_statement`, `WriteJob.membership_id`); the rest of their writes stay queued. A job that the previous process
was running is recovered at startup. Callers poll a status route (`GET .../agents/write-jobs/{job_id}`,
`GET .../automatic-review`); there are no webhooks or real-time pushes.

A proposal write is a background job only when the caller passes `?background=true`. The MCP tools always do; the
web UI's write call does not and waits for the answer. Also inside the request today: section regeneration,
cross-examination, the pain chain and document export. Do not restart the backend while a write, a review panel or
an answer pass is running.

---

## Database Tables

The tables as built (41, defined in `backend/app/models/`). Alembic owns the Postgres schema: change the models,
then write a revision (README.md, "Migrations"). Names are as SQLModel generates them, so some have no underscore.

```text
Core            client, campaign (offerings are campaigns of kind "offering"), proposal, agentconfig
Discovery       qarecord, transcript, crossexamination, painchainanalysis,
                proposalsource, proposaldefinitionsnapshot, conchsubmission, concheventinbox
Drafts          agentrun (every draft, edit and revision is a run), write_job, pricingmodel
Review          reviewdispatch (the outbox), reviewpanel, reviewround, reviewjob, reviewattempt,
                reviewfinding, reviewcorrection, reviewlease, reviewanswerpass
Estimation      engine_run, engine_run_trace, estimate_baseline, estimation_artifact, estimate_audit_event,
                estimate_check, estimate_check_reconciliation, estimate_comparison
Planning docs   planning_document, planning_document_version
Documents       generateddocument, proposal_visual_slot, proposal_visual_candidate, proposal_visual_request,
                proposal_visual_judgement, cover_judge_state
Model calls     llm_call (the ledger of every model call)
Commercial templates  offering_template_activation, offering_commercial, offering_version, catalog_cost_version, labor_role
```

Not built: `users`, `research_reports`, `proposal_scopes`, `prompt_templates` and `style_examples`. There is no
`proposal_versions` table; version history is the chain of `agentrun` rows.

### Important Table Notes

The field lists below are the brief's minimum. The models carry many more columns; read `backend/app/models/`.

#### proposals

Stores the master proposal record.

Fields:

```text
id
client_id
title
status
version
prepared_by
created_at
updated_at
```

#### qa_records

Stores individual Q&A answers.

Fields:

```text
id
proposal_id
section
question
answer
source
confidence_score
created_at
```

#### agent_runs

Stores every AI execution.

Fields:

```text
id
proposal_id
agent_name
input_json
output_json
model_used
tokens_used
cost
status
created_at
completed_at
error_message
```

#### pricing_models

Stores pricing strategy and calculations.

Fields:

```text
id
proposal_id
model_type
hourly_rate
estimated_hours
sprint_blocks
deposit_amount
weekly_burn
timeline_weeks
total_project_budget
value_inputs_json
value_outputs_json
created_at
```

---

## Coding Rules

### General

- Keep business logic out of route handlers.
- Route handlers should call services.
- Services should call repositories, agents, pricing calculators, or document generators.
- Use Pydantic schemas for all external inputs and outputs.
- Use SQLModel models for database entities.
- Store agent outputs as structured JSON whenever possible.
- Every agent run should be auditable.
- Do not silently overwrite generated proposal content.
- Use proposal versions.

### FastAPI

- Use dependency injection for DB sessions.
- Use dependency injection for current user.
- Keep routers small.
- Use `/api/v1` prefix.
- Raise explicit HTTP exceptions.
- Validate all file uploads.
- Do not trust transcript content.

### React

- Use typed API clients.
- Keep proposal workspace screens modular.
- Use TanStack Query for server state.
- Use forms with clear validation.
- Do not hide agent uncertainty from users.
- Show generated content as editable drafts.
- Make every AI output reviewable before export.

### AI

- Every agent should have a constrained role.
- Agents should return structured outputs.
- Do not allow agents to invent client facts.
- Store assumptions separately from facts.
- Store missing information separately.
- Store confidence scores.
- Use prior proposal examples for style guidance.
- Use retrieval when writing proposal sections.
- Keep final writing concise unless the user asks for a long proposal.

---

## Environment Variables

The settings are defined in `backend/app/core/config.py`; README.md ("Running and deploying") has the table with
defaults, and `backend/.env.example` lists them. The groups in use:

```text
# Database and files
DATABASE_URL=                 (compose sets Postgres; the default is SQLite)
POSTGRES_DB= POSTGRES_USER= POSTGRES_PASSWORD= POSTGRES_PORT=     (read by docker-compose.yml)
GENERATED_DOCUMENTS_DIR= CLIENT_ASSETS_DIR= CORS_ORIGIN_REGEX=

# Hermes gateway: the only model path. Proposer holds one gateway key and no provider key.
HERMES_API_BASE= HERMES_API_KEY= HERMES_API_KEY_FILE=
HERMES_PROFILE= HERMES_WRITER_PROFILES= HERMES_MODEL_ALIAS= HERMES_TIMEOUT_SECONDS=
HERMES_REQUIRE_ATTESTATION= HERMES_REVIEW_MANIFEST_FILE= HERMES_MAX_MESSAGE_CHARS=

# Workers and writing
ADVERSARIAL_WORKER_ENABLED= WRITE_WORKER_ENABLED= VISUALS_WORKER_ENABLED= PIPELINE_CONCURRENCY=
GOV_SECTION_WORKERS= GOV_SECTION_REASONING_EFFORT= PRICING_REASONING_EFFORT=
OFFERING_PLANNING_BUDGET_SECONDS= PLANNING_*=

# Integrations
FIREFLIES_API_KEY= COMFY_CLOUD_API_KEY= CONCH_*=
```

Never used, despite the original brief: `SECRET_KEY`, `FIRST_SUPERUSER*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`LITELLM_*`, `REDIS_URL`, `S3_*` and `SMTP_*`. Do not add a provider key: every model call goes through Hermes.

---

## Development Commands

README.md ("Running and deploying", "Tests", "Migrations") is the full reference. The short form:

Stack. Run compose only from the main checkout: it is the live project `proposer` with the live database. Source is
copied into the images, so a code change needs a rebuild.

```bash
docker compose up -d --build backend frontend
docker compose logs -f backend
scripts/sandbox.sh up        # a separate stack (project proposer-est) for work that must not touch live data
```

Checks. `scripts/check.sh` is the merge gate: every suite in Docker against a throwaway Postgres.

```bash
scripts/check.sh                                              # the gate (also the pre-push hook and CI)
(cd backend && python -m pytest -q -m "not pipeline and not smoke")    # the quick backend loop
(cd mcp-server && .venv/bin/python -m pytest -q)
(cd frontend && npm run build && npm test)                    # tsc + Vite build, then Vitest
```

There is no ruff, mypy or eslint configuration in the repo, and no `npm run lint`.

Database migrations, from the repository root with `DATABASE_URL` naming a Postgres at head:

```bash
alembic -c backend/alembic.ini revision --autogenerate -m "description"    # then read the revision it writes
alembic -c backend/alembic.ini upgrade head                                # the app also does this at startup
```

---

## MVP Definition

The first MVP should include:

1. User login
2. Client creation
3. Proposal creation
4. Interactive Q&A mode
5. Transcript upload
6. Transcript extraction
7. Cross-examination
8. Pain chain analysis
9. T&M pricing calculator
10. Labor value pricing calculator
11. Proposal draft generation
12. Executive summary generation
13. DOCX export

Do not overbuild the first version.

The first goal is to reduce Brandon's proposal drafting time while improving consistency and preserving reasoning.

Status, 2026-11-11: items 2 to 13 are built. Item 1, user login, was never built; the app has no accounts and relies
on the deployment's access boundary.

---

## Future Features

Status, 2026-11-11. Built since this list was written: full PDF export, industry-specific templates (the Gov
profile, planning and audit engagements, offerings; the Thunderstaff subscription variant was built and then retired on 2026-12-05), MSA template selection,
and version history through agent runs (there is no side-by-side comparison view). The rest are still open.

Potential future features:

- Full PDF export
- Proposal version comparison
- Multi-tenant support
- Client portal
- Proposal approval workflow
- E-signature integration
- CRM integration
- Stripe deposit payment link
- Prior proposal retrieval
- Style tuning based on accepted proposals
- Proposal win/loss analytics
- Pricing recommendation analytics
- Industry-specific proposal templates
- MSA clause selection
- Automated research packet generation

---

## Quality Bar

A generated proposal is acceptable only if:

- It reflects the actual discovery record.
- It names the real client problem.
- It connects pain to scope.
- It explains pricing clearly.
- It includes deposit, weekly burn, and timeline when appropriate.
- It sounds like Brandon wrote it.
- It avoids generic AI filler.
- It does not invent facts.
- It is ready for Brandon to edit, not necessarily send without review.

---

## Non-Negotiables

- Preserve original Q&A.
- Preserve assumptions separately from facts.
- Preserve agent runs.
- Preserve pricing calculations.
- Always make generated proposal text editable.
- Always allow Brandon to override AI recommendations.
- Always maintain proposal version history.
- Never send a proposal automatically.
- Never modify the MSA legal language unless explicitly instructed.
- Never represent estimates as guarantees.
- Never hide uncertainty.

---

## One-Sentence Product Definition

This system is an AI-powered proposal intelligence engine that interrogates client needs, extracts pain from conversations, researches the business case, calculates value-based pricing, and generates Hoyack-style proposals with executive summaries and MSA-ready outputs.
