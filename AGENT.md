# AGENT.md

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

This project is based on the FastAPI Full Stack Project Generator pattern.

Core stack:

- FastAPI
- React
- TypeScript
- Chakra UI
- TanStack Query
- TanStack Router
- SQLModel
- PostgreSQL
- pgvector
- Docker
- Docker Compose
- GitHub Actions
- Traefik
- JWT authentication

AI and proposal-specific stack:

- hermes_client (chat_text / chat_json; CrewAI was removed and must not be reintroduced)
- LiteLLM
- Redis
- Dramatiq or Celery
- Pydantic
- python-docx or docxtpl
- WeasyPrint or LibreOffice headless for PDF generation
- S3-compatible object storage for uploaded transcripts and generated documents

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

Recommended top-level proposal structure:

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

Recommended FastAPI backend structure:

```text
backend/app/
  api/
    routes/
      clients.py
      proposals.py
      interviews.py
      transcripts.py
      agents.py
      pricing.py
      documents.py
      research.py

  core/
    config.py
    security.py

  models/
    client.py
    proposal.py
    qa_record.py
    pain_chain.py
    research_report.py
    pricing_model.py
    document.py
    agent_run.py
    prompt_template.py
    style_example.py

  schemas/
    proposal_schema.py
    qa_schema.py
    pricing_schema.py
    agent_output_schema.py
    document_schema.py

  services/
    proposal_service.py
    transcript_service.py
    pricing_service.py
    document_service.py
    research_service.py
    memory_service.py

  agents/
    crew.py
    interrogator.py
    transcript_extractor.py
    cross_examiner.py
    pain_chain_analyst.py
    research_agent.py
    scope_writer.py
    pricing_strategist.py
    proposal_writer.py
    document_generator.py

  workers/
    tasks.py

  templates/
    proposals/
      hoyack_standard.docx
    msa/
      hoyack_msa.docx
```

---

## Frontend Module Structure

Recommended React frontend structure:

```text
frontend/src/
  routes/
    login/
    dashboard/
    clients/
    proposals/
    proposals/$proposalId/
    proposals/$proposalId/interview/
    proposals/$proposalId/transcript/
    proposals/$proposalId/pain-chain/
    proposals/$proposalId/pricing/
    proposals/$proposalId/draft/
    proposals/$proposalId/export/

  components/
    ProposalCard.tsx
    ClientForm.tsx
    InterviewChat.tsx
    TranscriptUploader.tsx
    PainChainView.tsx
    PricingCalculator.tsx
    ProposalEditor.tsx
    DocumentExportPanel.tsx
    AgentRunStatus.tsx

  api/
    clients.ts
    proposals.ts
    agents.ts
    pricing.ts
    documents.ts

  types/
    proposal.ts
    pricing.ts
    agents.ts
```

---

## API Design

Use REST-style endpoints under:

```text
/api/v1
```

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
```

### Pricing

```http
POST /api/v1/proposals/{proposal_id}/pricing/t-and-m
POST /api/v1/proposals/{proposal_id}/pricing/labor-value
POST /api/v1/proposals/{proposal_id}/pricing/lost-opportunity
POST /api/v1/proposals/{proposal_id}/pricing/revenue-enablement
POST /api/v1/proposals/{proposal_id}/pricing/risk-reduction
POST /api/v1/proposals/{proposal_id}/pricing/strategic-data
```

### Documents

```http
POST /api/v1/proposals/{proposal_id}/documents/docx
POST /api/v1/proposals/{proposal_id}/documents/pdf
GET /api/v1/proposals/{proposal_id}/documents
```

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

This applies to:

- Transcript analysis
- Deep research
- Cross-examination
- Pain chain generation
- Pricing strategy
- Full proposal generation
- DOCX/PDF generation

---

## Database Tables

Recommended tables:

```text
users
clients
proposals
proposal_inputs
qa_records
cross_examinations
pain_chain_analyses
research_reports
pricing_models
proposal_scopes
proposal_versions
generated_documents
agent_runs
prompt_templates
style_examples
```

### Important Table Notes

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

Expected environment variables may include:

```text
PROJECT_NAME=
ENVIRONMENT=
DOMAIN=
STACK_NAME=

POSTGRES_SERVER=
POSTGRES_PORT=
POSTGRES_DB=
POSTGRES_USER=
POSTGRES_PASSWORD=

SECRET_KEY=
FIRST_SUPERUSER=
FIRST_SUPERUSER_PASSWORD=

BACKEND_CORS_ORIGINS=

OPENAI_API_KEY=
ANTHROPIC_API_KEY=
LITELLM_API_BASE=
LITELLM_MODEL=

REDIS_URL=

S3_ENDPOINT_URL=
S3_ACCESS_KEY_ID=
S3_SECRET_ACCESS_KEY=
S3_BUCKET_NAME=

SMTP_HOST=
SMTP_PORT=
SMTP_USER=
SMTP_PASSWORD=
EMAILS_FROM_EMAIL=
```

---

## Development Commands

Use the commands from the FastAPI full-stack template where applicable.

Common commands:

```bash
docker compose up -d
docker compose logs
docker compose down
```

Backend:

```bash
cd backend
pytest
ruff check .
mypy app
```

Frontend:

```bash
cd frontend
npm install
npm run dev
npm run build
npm run lint
```

Database migrations:

```bash
cd backend
alembic revision --autogenerate -m "description"
alembic upgrade head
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

---

## Future Features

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
