# NorthStar / Proposer — Offer Template System

**Version:** 1.0 | **Date:** 2026-12-05 | **Status:** Proposed implementation specification  
**Repository:** `hoyackagency/proposer` | **Audience:** Product, engineering, QA  
**Scope:** Shared template framework, three built-in templates, six importable sample offers.

## 1. Objective and scope

Proposer shall allow a technology services organization to configure reusable offers that reflect its actual commercial and delivery model, extract customer-specific requirements, deterministically estimate and price the engagement, and generate an evidence-backed proposal. A template is a commercial engine, not a document layout. The same organization may activate multiple templates and publish multiple offers of each type.

| Template ID | Display name | Importable sample offers |
|---|---|---|
| `managed_services` | Managed Services (MSP) | Managed IT Services; Managed DevOps |
| `software_development` | Software Development | Greenfield Development; Brownfield / Orphan Adoption |
| `consulting` | Consulting | AI Governance; General Consulting |

MVP supports exactly one template per offer and one primary offer version per new template-aware proposal. Multiple optional components within an offer and alternative quotes are allowed; cross-template composition is deferred. Dedicated physical/on-premises security and managed SOC offerings are excluded; normal IT endpoint protection and DevOps security hygiene are included where configured. No PSA replacement, ticketing, provisioning, billing execution or live distributor synchronization is required.

## 2. Current-state constraints and integration decisions

The supplied Proposer README describes campaigns as reusable blueprints with voice, win themes, audience, deliverables, exclusions, pricing defaults and variants (`hoyack_consultative`, `thunderstaff_subscription`). Multiple campaigns can be attached; first non-default variant wins. `gov` is a separate proposal document profile. Planning engagements accept `greenfield`, `brownfield`, `audit` and optional `poc`, `sprint`, `program` tiers; the planning calculator prices planning only. The phase-1 estimation and sliding capacity-rate engines exist with tests but are described as not wired to the writer or API. Current implementation includes FastAPI, SQLModel, Alembic, React, MCP, immutable discovery definition snapshots and an adversarial review that protects pricing from narrative revisions.

The new offer framework must not reinterpret existing campaigns, automatically convert old proposals or claim that implementation estimation is already connected. For template-aware proposals, the selected offer is the commercial authority; campaign context remains optional messaging/positioning input and cannot override pricing, scope or SLA. The `gov` document profile stays orthogonal. Preserve the existing legacy writer, campaigns, subscription and planning flows until explicit migration. Existing offers or campaign configurations may be imported via preview, mapping and owner confirmation; never silently migrate pricing. Inventory existing source schemas, current branch, pricing modules and callers before implementation; README snapshots are not a substitute for source inspection.

## 3. Domain terminology and ownership

| Object | Ownership and behavior |
|---|---|
| Template | Platform-owned, registered commercial type with stable ID |
| Template version | Immutable schemas, supported primitives, calculator and validation version |
| Template activation | Tenant-owned enablement and shared configuration defaults |
| Sample offer | Platform-owned, immutable import recipe pinned to a compatible template version |
| Catalog item | Tenant-owned service, product, license, labor role or expense |
| Offer | Tenant-owned editable commercial package, one template |
| Offer version | Immutable published configuration including component rules and references |
| Discovery snapshot | Customer-specific inputs and evidence, pinned to a proposal revision |
| Quote snapshot | Immutable inputs, resolved cost versions, algorithm version, results and warnings |
| Proposal | Customer-facing narrative, scope and approved commercial schedule |
| Document profile | Layout, section structure and export rules; independent of commercial template |

Template activation is optional and reversible (disable creation, preserve history). Sample import creates a draft copy, not a live reference; later sample updates never overwrite tenant customizations. Import repeated samples with explicit clone intent or idempotency key. Offers can be cloned, archived, revised and published. Published versions cannot be edited; new drafts fork them. Archive never destroys historical references.

## 4. User experience and functional requirements

| ID | Requirement |
|---|---|
| FT-01 | Template library lists available templates, description, estimation model, supported sample offers, version and activation state. |
| FT-02 | Activate a template during onboarding or Settings; unrelated fields must not appear in the organization intake. |
| FT-03 | Import sample offer, preview included catalog entries and dependencies, map existing entries, resolve conflicts and create a draft. |
| FT-04 | Create blank offer, clone any authorized offer, configure components and terms, validate, preview and publish. |
| FT-05 | Catalog manager supports custom units, classifications, roles, licenses, services, effective-dated cost revisions and CSV import preview. |
| FT-06 | Quick mode supports existing rates and basic quantities. Advanced mode exposes cost-driven pricing, workload, margin and contractual policies. Both save the same canonical model. |
| FT-07 | Offer editor provides Overview, Scope, Quantities, Costs, Pricing, Delivery, Terms and Test Quote tabs; fields are template-specific. |
| FT-08 | Proposal workflow selects offer version, extracts discovery from existing sources, collects missing fields, generates quote preview, runs checks and writes narrative. |
| FT-09 | Quote workspace presents internal profitability and customer schedule separately; supports scenario comparison and explicit overrides. |
| FT-10 | Editing discovery or pricing creates a new quote snapshot and marks prior draft pricing stale until regenerated/reconciled. |
| FT-11 | Publishing requires valid configuration and role authorization; missing material costs may permit a draft but not a margin-certified quote. |
| FT-12 | Archived offers and disabled templates remain readable in existing proposals; no implicit upgrade to a new template version. |

Onboarding: select business lines → activate templates → import samples or create blank offers → configure common organization facts, experience and capabilities → configure reusable catalog → validate/test quote → publish. Allow save/resume, skip irrelevant sections and revisit settings. Do not make users repeat organization data or shared costs. Sample imports should leave unknown tenant economics unset; optional demo numbers must be clearly marked, never silently become live prices.

## 5. Shared template runtime

Implement a modular registry inside Proposer, not a separate network service. Templates are trusted, shipped Python implementations; tenant configuration is schema-validated data, never arbitrary executable code. Use Pydantic discriminated configuration models and JSON Schema plus UI metadata. Support custom frontend components for advanced calculators without requiring a new frontend shell.

Suggested interface (names subject to source conventions):

```python
class OfferTemplate(Protocol):
    key: str
    version: str
    def configuration_schema(self) -> dict: ...
    def discovery_schema(self, offer) -> dict: ...
    def validate_offer(self, offer, catalogs) -> ValidationResult: ...
    def normalize_discovery(self, evidence, offer) -> DiscoveryResult: ...
    def estimate_workload(self, inputs, offer) -> WorkloadResult: ...
    def calculate_quote(self, inputs, offer, cost_snapshot) -> QuoteResult: ...
    def evaluate_risk(self, quote, inputs, offer) -> RiskResult: ...
    def writer_context(self, quote, offer, evidence) -> WriterContext: ...
    def validate_draft(self, draft, quote, offer) -> ValidationResult: ...
```

The normalization contract may accept AI-extracted candidates; deterministic validation and authorized confirmation govern final inputs. All calculators are pure functions of versioned inputs. Shared rules: flat, per-unit, volume-band, graduated tier, minimum units, minimum revenue, bundled allowance, excess quantity, cost-plus, margin, markup, percentage surcharge, discount, dependency, exclusion, conditional component, amortization, proration and rounding. Explicitly define graduated vs all-units tier semantics, quantity scope and billing period. Validate a directed acyclic dependency graph; reject cycles, ambiguous quantity mappings and incompatible components. No free-form expression evaluation. Rule order: normalize quantities → resolve dependencies/allowances → resolve cost and workload → calculate base prices → discounts/surcharges → floors → rounding → recompute actual margin → validate. Tax is separate and excluded unless configured through a future authoritative tax mechanism.

Price policies: fixed sell rate, fixed amount, target gross margin, markup, pass-through, included in parent package, optional/required add-on, customer-provided, usage estimate. Internal costs are recorded even when included at zero incremental customer charge. Prevent double-counting by unique cost allocation keys and component coverage validation. Support explicit fixed quote vs variable estimated usage, recurring vs one-time lines, customer and supplier commitment independently from invoicing cadence. Recurring equivalent and cash timing are distinct.

Money uses Decimal and ISO currency; reject mixed currencies absent an explicit approved exchange-rate snapshot. Define rounding at displayed line subtotal, reconcile aggregate amounts, preserve unrounded intermediate values and use documented precision. Margin = (revenue − direct delivery cost) / revenue; price = cost / (1 − margin). Markup = (price − cost) / cost. Target margin >= 100% or negative quantities are invalid. Zero-revenue margin is undefined; zero cost with margin-only pricing requires explicit fixed price or approval. Weighted/blended margin uses totals, not averages. Pricing policies resolve organization → category → item → offer → authorized quote override; package-level and line-level policy must be explicitly distinguished. Margin floors apply after discounts. General overhead, cash flow, contribution and gross margin are separately labeled.

## 6. Managed Services template (MSP)

### 6.1 Catalog and quantity drivers

| Category | Seed services / units |
|---|---|
| End user support | Full, light, frontline, VIP, remote, contractor, shared-device and custom users; user/ticket/hour |
| Endpoints | Workstations, laptops, thin clients, tablets, phones; device |
| Infrastructure | Physical/virtual servers, hypervisors, NAS/SAN, cloud workloads; server/VM/host/TB |
| Networking | Router, switch, gateway, access point, controller, SD-WAN; device/site |
| Office equipment | Printers, scanners, multifunction devices; device/page |
| Productivity | Microsoft 365, Google Workspace; license/mailbox/user |
| Management and protection | RMM, PSA, patching, antivirus/EDR, email protection, MDM, identity/MFA, documentation, remote access; endpoint/user/tenant |
| Data protection | Backup, storage, replication, recovery testing; workload/GB/TB |
| Telecom | VoIP, hosted PBX, online phones, extensions, SIP trunks, circuits, minutes; seat/channel/circuit/usage |
| IT operations | On-site support, vendor management, procurement, reporting, vCIO; visit/hour/site/organization |
| Transition | Inventory, deployment, migrations, remediation, offboarding; user/device/hour/fixed |
| DevOps | Repositories, pipelines, clusters, services, environments, cloud accounts, databases, observability, incidents; resource/hour/usage |

All seed classes are editable tenant defaults; support custom classes and units. User, device, license and site counts are independent, with explicit relationships and allowances (e.g., one endpoint included per covered user, extras separately charged). Capture location/group breakdown, coverage, ownership, existing license status and supported vs unsupported assets. Quantity source supports confirmed count, inventory import, derived count, estimated range, or unknown. Zero and unknown are different values.

### 6.2 Vendor and licensing catalog

Required attributes as applicable: vendor, SKU, plan, unit, currency, supplier net cost, optional retail price, cost version/effective date, expiration, distributor, quantity source, min purchase quantity, volume tier, included allowance, supplier term, supplier billing cadence, customer term, customer billing cadence, renewal date, reduction/cancellation restrictions, customer-owned flag, dependencies and optional allocation policy. Model annual prepayment separately from annual commitments billed monthly. Detect uncovered supplier commitment if customer can terminate or reduce seats earlier. Shared tools (e.g. PSA) allocate using configured denominator; never charge entire pooled cost to every customer. No hardcoded vendor costs. Stale/missing required costs produce warning or block depending on quote policy.

### 6.3 Labor and workload

Configure effective productive-hour cost per role (L1/L2/L3, network, cloud, DevOps, account manager, vCIO, onsite, PM, custom), or derive from annual loaded compensation / annual productive hours. Productive hours = available paid hours × configured productive utilization; avoid applying utilization twice. External labor, on-call standby, travel, minimum dispatch and overhead allocation are explicit cost components.

Workload methods per non-overlapping activity: fixed hours; hours per user/device/site/resource; ticket rate × average handling duration; scheduled task count × frequency × duration; allocated FTE; historical measured workload; blended activity model. Support role distribution, escalation probabilities, complexity factors scoped to relevant activities and configurable bounds. Separate reactive labor, proactive maintenance, strategic/account management, onsite/travel, on-call and onboarding. Distinguish workload estimate from customer entitlement. For 24/7 SLA, check availability and coverage resources; ticket hours alone do not establish feasibility. Inputs carry provenance and confidence; no unconfirmed coefficients masquerade as benchmarks.

Example (illustrative): 50 users × 0.6 tickets/user/month × 35/60 hours = 17.5 reactive hours; 12 proactive + 4 site hours = 33.5 hours. At $50/hr labor cost = $1,675; 65 endpoints × $12 tooling = $780; 50 licenses × $22 = $1,100; total $3,555; at 50% blended target margin, price $7,110. Stress 60 labor hours at same selling price: gross margin 31.36%; break-even 104.6 hours, before general overhead. Production supports item margins and role rates, unlike this simplified example.

### 6.4 Pricing and service commitments

Support fixed recurring package, per-user, per-device, hybrid, per-site, per-server, per-license, per-resource, usage, retainer, prepaid block, monitoring-only, cost-plus and combinations. Configure minimum seat/device count and minimum monthly revenue, inclusive/exclusive service charges, one-time onboarding, waived fee, amortized onboarding with early-termination exposure, optional hardware resale and usage true-ups. Allow customer-facing tier comparisons via separate offers. Internal report shows recurring and one-time revenue/cost/margin, expected workload, effective price/unit, supplier commitments, first-year value, downside scenarios and break-even. Do not include optional items in committed total until selected.

Service terms: service window/time zone, support channels, severity definitions, response vs restoration objectives, remote/onsite inclusion, travel, after-hours premium, escalation, exclusions, project work, unsupported equipment, fair-use thresholds, overage rates, onboarding/offboarding, SLA dependencies, minimum contract term, renewals, price escalation and change control. Flag contradictory obligations and require remediation when material assumptions fail.

### 6.5 Discovery requirements

Collect organization size, locations/time zones, inventory by type, supported users, existing vendor stack and contracts, ticket history and response expectations, incumbent MSP/internal IT responsibility, documentation quality, aging equipment, backup/recovery needs, transition scope, business outcomes and growth. Only ask fields relevant to selected components. Material unknown quantities trigger questions or explicitly labeled conditional estimates; final fixed-price quote cannot silently assume zero.

### 6.6 Sample M1 — Managed IT Services

Default recipe: hybrid user/device/site service, remote business-hours helpdesk, endpoint RMM and antivirus, patching, routine network and server maintenance, backup checks, reporting, optional productivity licenses, printer support, VoIP, onsite and onboarding. Default service bundle includes one workstation per covered user; excess endpoints can be separately priced. Configure recurring price via fixed unit rates or target margins. Explicit exclusions: major migrations, hardware purchases, unsupported legacy systems, dedicated SOC, physical security and unapproved after-hours support. All numerical rates, SLAs, labor assumptions and vendor SKUs require tenant confirmation. Discovery: users, asset counts, locations, tickets, support model, license ownership and transition.

### 6.7 Sample M2 — Managed DevOps

Default recipe: recurring platform operations with base retainer plus optional resource and usage charges. Drivers: cloud accounts/projects, environments (dev/test/staging/prod), clusters/nodes, workloads/services, repositories, CI/CD pipelines, databases, observability usage, incident rate and release frequency. Catalog includes cloud administration, infrastructure-as-code maintenance, pipeline health, deployment support, observability, backup/restore checks, vulnerability patching, incident triage, cost optimization and reporting. Cost model: platform/SRE/DevOps role hours, on-call allocation, monitoring licenses, cloud spend (customer-direct/pass-through/resale), and third-party support. Discovery: architecture, criticality, deployment cadence, operational ownership, existing IaC, runbooks, availability targets, incident history, access dependencies and compliance constraints. Onboarding: access, inventory, CI/CD review, baseline monitoring, runbooks and transition. Exclude feature development, major replatforming, 24/7 coverage without capacity and dedicated security operations unless separately authorized within scope. Offer can be retainer-only, per-resource, hybrid or monitoring plus billable remediation. Capture shared-responsibility matrix and response coverage. No separate template required; reuse MSP cost, unit and workload engine.

## 7. Software Development template

Use existing Proposer estimation capabilities where verified. Do not create a parallel sizing implementation. Adapter must map existing constants registry, SFP sizing, PDR, uncertainty cone, milestones, repeatability, AI activities and sliding capacity-rate engine to versioned workload and quote outputs where applicable. Verify actual code signatures, units and test contracts first. Do not invent SFP weights or PDR constants; use versioned existing registry. Preserve current planning catalog and its explicit planning-only boundary. Implementation pricing must remain unavailable until its route/writer integration is verified.

Configuration: delivery roles and cost/bill rates, sizing method, sizing constants version, productivity assumptions, AI activity treatment, complexity/reuse, uncertainty assumptions, team capacity, sprint duration, milestone/payment preferences, pricing methods (T&M, fixed, capacity block, retainer, approved value pricing), scope constraints, discovery/planning fees, acceptance, warranty and change control. Quote outputs: assumptions, scope decomposition, estimated effort/range, capacity, schedule, milestones, cost/price, risk and dependencies. Scheduling must use available capacity and dependency constraints; uncertainty is not an excuse for unsupported precision. For planning quotes, only approved planning catalog fees apply; implementation estimates, if allowed later, must be clearly separate and not committed.

### Sample S1 — Greenfield Development

New product/application build. Discovery: business outcomes, users, workflows, requirements, integrations, data, UI, security, nonfunctional needs, hosting, acceptance criteria, deadlines and budget. Deliverables: discovery/specification, architecture, implementation, testing, release and handover, only as selected. Support planning-first (`engagement_kind=greenfield`, optional `poc/sprint/program`) and implementation quote after scope validation. Defaults favor phased delivery with explicit uncertainty and change control. Exclude unknown scope, ongoing operations and unapproved third-party costs. No universal sprint rates or fixed implementation hours seeded.

### Sample S2 — Brownfield / Orphan Adoption

Takeover of existing codebase, modernization, maintenance and delivery enablement. Discovery: repos, stack, ownership/access, documentation, deployment environments, dependencies, tests, CI/CD, data, defects, security posture, technical debt, prior vendor handoff and operational risks. Default phases: codebase intake and assessment → stabilization plan → prioritized remediation/adoption → delivery or handover. Use `engagement_kind=brownfield` for planning and `audit` where explicitly selected. Quote assessment independently from unknown remediation. Existing-system uncertainty, lack of access or unverified deployment must trigger planning-only or conditional scope rather than invented commitments. Include optional capacity blocks for ongoing engineering; ongoing infrastructure operations remain outside this offer unless explicitly scoped as project work.

## 8. Consulting template

Professional expertise and deliverable-based services. Configuration: consultant roles, effective costs, billing rates, availability, session duration, prep/follow-up time, travel, blocks, utilization, deliverables, cadence, payment terms, expense treatment, margin floor and exclusions. Pricing modes: hourly/day rate, prepaid block, recurring advisory retainer, fixed deliverable, milestone, optional approved value pricing. Support capped vs uncapped hours, expiry/rollover, overages, minimum commitments, unused hours, included meetings and cancellation rules. Avoid treating unused block hours as guaranteed profit; model committed capacity cost separately. Discovery: objectives, stakeholders, current state, desired outcomes, constraints, access, decision authority, deliverables, cadence, timeline and acceptance. Estimate by role/activity/quantity or approved fixed allowance; calculate costs and pricing deterministically. Reuse existing T&M, labor-value and value pricing where source verification supports it; value pricing requires explicit commercial assumptions and approval, never fabricated ROI.

### Sample C1 — AI Governance

Advisory/assessment offer covering AI inventory, use-case risk classification, governance operating model, policy development, human oversight, vendor/model assessment, data handling, evaluation, monitoring, incident escalation, training and governance roadmap. Deliverables configurable: current-state assessment, risk register, policy drafts, controls matrix, recommendations and recurring governance reviews. Discovery: AI systems, business uses, stakeholders, data sensitivity, jurisdictions/industry, existing policies, model providers, ownership, oversight and desired artifacts. Quote by assessment/workshop/deliverable, consulting hours or advisory retainer. Exclude legal opinions, formal certification, guaranteed compliance, implementation and managed monitoring unless explicitly defined; no legal framework compliance claim without evidence. This is a sample consulting configuration, not a distinct engine.

### Sample C2 — General Consulting

Reusable advisory offer for discovery workshops, technical assessment, architecture, strategic guidance, roadmaps, executive advisory, fractional technical leadership and defined deliverables. Support hourly, blocks, retainer and fixed engagement. Default scope editable; explicitly distinguish advisory from implementation and operational responsibility. Discovery includes decision context, expected outputs, stakeholders, capacity, timeline, dependencies and acceptance. No hardcoded rate; current organization rates may be selected by owner.

## 9. Quote and proposal pipeline

1. Select tenant, customer and published offer version; pin template version.
2. Import/collect existing interview, transcript, notes, inventory and other approved evidence; AI extracts structured candidates with source pointers.
3. Resolve required fields, conflicts, uncertainty and customer confirmations. Freeze discovery snapshot.
4. Resolve cost versions as of quote date; execute workload and deterministic quote; persist results, assumptions, warnings and engine version/hash.
5. Display internal economics, downside scenarios and customer-facing schedule. Authorized owner resolves blockers or records permitted exception.
6. Generate narrative using allowed scope, customer facts, approved quantities/prices and experience evidence; pricing tables rendered directly from snapshot.
7. Run mechanical validation and existing adversarial review; apply template-specific CFO/COO/CTO/CEO criteria. Revisions may not change commercial data or add obligations outside approved scope.
8. Validate final draft; export DOCX/PDF/Markdown, optionally MSA/document profile, preserving commercial schedule. Mark issued revision immutable. Requote creates new revision, not mutation.

Quote states: draft → needs_input / invalid → calculated → needs_approval (if required) → approved → superseded. Offer states: draft → published → archived. Use explicit transition guards; no implicit publishing via AI. Proposal may remain in draft with unresolved inputs; export as clearly labeled indicative draft only if policy permits, never as an approved firm quote. Existing legacy review verdict remains informational; new mechanical commercial validation is an independent gate. A failed AI review cannot certify invalid pricing.

Quote contract: IDs, tenant, currency, offer/template/cost/discovery versions, engine version, normalized quantities, workload by role/activity, cost allocations, recurring/one-time/usage line items, billing and commitment schedules, totals, gross margin by category and total, scenario outputs, assumptions, source references, validation issues and approval record. Customer projection excludes internal unit costs, margin, salaries, risk notes and reviewer prompts. Writer receives only needed context, with private data minimized; customer export and presenter payload use public projection only.

## 10. Persistence and security

Proposed logical entities (map to actual schema after audit): `offer_template`, `offer_template_version`, `template_activation`, `sample_offer`, `catalog_item`, `catalog_cost_version`, `unit_definition`, `classification`, `labor_role`, `offer`, `offer_version`, `offer_component`, `pricing_rule`, `discovery_snapshot`, `quote_snapshot`, `quote_line`, `commercial_approval`, `audit_event`. Shared commercial objects relational; template-specific payloads validated JSONB; use existing SQLModel/Alembic conventions. Reuse current snapshots and pricing records where compatible instead of duplicating. Stable IDs, foreign keys, tenant-scoped uniqueness and indexes; immutable revisions with explicit archival. Keep historical catalog cost values and calculator version for replay.

All reads/writes must enforce authenticated tenant membership and permissions at service boundary and database layer where supported. Roles: viewer (read authorized public/internal projections as allowed), estimator/editor (draft and simulate), approver (publish/override), admin (catalog and policy management). Separate permissions for confidential economics. Tenant-scoped service tokens for MCP and integrations; validate ownership on nested IDs, imports, jobs, exports and callbacks. Supabase JWT integration and tenant isolation are release prerequisites for public access; supplied architecture inventory describes Proposer REST as unauthenticated at snapshot time. Do not expose new endpoints until verified. Migration roles separate from runtime roles; test cross-tenant access with privileged backend connections. Audit price overrides and publication actor/time/reason, with secrets and sensitive costs redacted from ordinary telemetry.

## 11. REST and MCP contract proposal

All REST paths under `/api/v1`; adapt to existing route conventions.

| Operation | REST | MCP equivalent |
|---|---|---|
| Browse library | GET /offer-templates | list_offer_templates |
| Template details | GET /offer-templates/{key}/versions/{version} | get_offer_template |
| Activate | POST /offer-templates/{key}/activate | activate_offer_template |
| Sample library | GET /offer-templates/{key}/samples | list_sample_offers |
| Import sample | POST /offers/import-sample | import_sample_offer |
| Catalog CRUD | /offer-catalog/items | list/create/update_catalog_item |
| Cost revision | POST /offer-catalog/items/{id}/cost-versions | update_vendor_cost |
| Offer CRUD/clone | /offers; POST /offers/{id}/clone | list/create/update/clone_offer |
| Validate | POST /offers/{id}/validate | validate_offer |
| Publish | POST /offers/{id}/publish | publish_offer_version |
| Discovery schema | GET /offers/{id}/discovery-schema | get_discovery_requirements |
| Quote preview | POST /offers/{id}/quote-preview | calculate_offer_price |
| Scenario compare | POST /offers/{id}/simulate | simulate_margin |
| Attach to proposal | POST /proposals/{id}/offer | select_proposal_offer |
| Persist quote | POST /proposals/{id}/quotes | create_proposal_quote |
| Approve | POST /proposals/{id}/quotes/{qid}/approve | approve_proposal_quote |

Read-only simulation is non-mutating. Persist/import/publish operations require explicit intent, idempotency keys where appropriate, optimistic concurrency for draft updates and tenant authorization. Structured errors include path, code, severity, explanation and remediation. Existing write-from-input and document endpoints integrate offer selection and quote snapshot ID without breaking legacy callers; expose same service layer through MCP, not alternate calculator logic. Authoritative price override approval must not be bypassable via MCP.

## 12. Migration, testing and release plan

**Phase A — foundation:** Audit live code; document campaign/offer mapping and tenancy dependencies; implement registry, sample manifest, schemas, migrations, versioning and shared pricing primitives. Existing flows must remain unchanged. Feature flag new UI and template-aware path.

**Phase B — MSP:** Implement quantity drivers, catalogs, license commitments, workload, hybrid pricing, scenarios, Managed IT and Managed DevOps seed recipes; build configuration/test-quote screens.

**Phase C — software development:** Adapter existing estimation/planning engines; wire verified implementation estimator to quote pipeline; import Greenfield and Brownfield samples; preserve planning-only guards and existing outputs.

**Phase D — consulting:** Implement role/activity/retainer/block configuration, reuse verified calculators, seed AI Governance and General Consulting.

**Phase E — integration:** Dynamic discovery, writer context, commercial validation, review and exports; REST/MCP parity, NorthStar frontend onboarding/offer library and Sales-Funnel-Hub handoff schema. Test feature flags, tenant isolation and rollback. Pilot with representative MSP and consulting/development organizations before general availability.

### Acceptance matrix

| ID | Given / when / then |
|---|---|
| AC-01 | Activate one template; import both compatible samples; create a third custom offer; all share template ID and have independent configurations. |
| AC-02 | Import same sample with same idempotency key; exactly one draft exists. Clone explicitly creates independent draft. |
| AC-03 | Edit published offer; old version remains unchanged and previous quote replays exactly. |
| AC-04 | MSP supports 50 users and 65 devices; one-device allowance produces 15 extra covered devices, not 65 extra; licensing quantity remains independent. |
| AC-05 | $1,000 cost and 50% margin produce $2,000 price; 50% markup produces $1,500. Blended margin computed from totals. |
| AC-06 | MSP workload fixture in §6.3 produces 33.5 hours, $3,555 cost, $7,110 price, 31.36% stressed margin. |
| AC-07 | Per-user bundle includes RMM; internal RMM cost is counted once; customer is not separately charged. |
| AC-08 | Annual vendor commitment and monthly customer cancellation generate exposure warning/block according to policy. |
| AC-09 | Missing asset count is unknown, not zero; firm quote blocked when required; irrelevant telecom questions omitted if excluded. |
| AC-10 | Discounts below margin floor require authorized exception; unauthorized override fails REST and MCP. |
| AC-11 | Managed DevOps sample prices base retainer plus resource quantities/usage and role hours; no dependency on generic workstation count. |
| AC-12 | Greenfield and Brownfield planning quotes use existing planning catalog; no implementation price in planning schedule. |
| AC-13 | Brownfield missing repository evidence triggers assessment-first/conditional scope; no invented effort or implementation commitment. |
| AC-14 | Consulting block/retainer models separate included hours, additional rate and capacity cost; AI Governance does not promise certification. |
| AC-15 | Writer/reviewer attempts to alter quote amount or SLA are rejected; customer exports match approved schedule exactly and omit private costs. |
| AC-16 | Cross-tenant IDs, catalog reads, quote writes, MCP calls and export access are denied. |
| AC-17 | Invalid rule cycle, negative quantity, unsupported currency conversion and margin >=100% fail validation. |
| AC-18 | Existing campaigns, Thunderstaff, gov, planning, source snapshots and exports retain behavior; legacy goldens pass. |
| AC-19 | Template disabled/offer archived; historic proposal remains renderable, no new proposal uses unavailable offer. |
| AC-20 | Cost version changes after issuance; issued quote is unchanged; new quote resolves current approved cost version. |
| AC-21 | Required calculator is not wired or version unavailable; fail closed rather than let model invent price. |
| AC-22 | Customer line sums match totals, billing cadence and term distinguish annual commitments from monthly equivalents; optional items excluded until selected. |

Tests: unit/property tests for rule arithmetic and boundaries; fixture-based calculator goldens; Postgres migration and rollback rehearsal; tenant/security tests; REST/MCP parity; browser flow for all six samples; adversarial narrative injection tests; export golden checks; legacy regression. Run existing repository merge gate after verifying its current definition. Require no destructive data migration, feature-flag rollback and backward-compatible schema changes. Release requires successful end-to-end draft → quote → review → export for each sample and validated cost confidentiality.

## 13. Explicit decisions, limitations and open items

Confirmed product direction: user-facing template system; one template to many offers; managed services includes Managed DevOps; software development includes Greenfield and Brownfield; consulting includes AI Governance and General Consulting; sample offers importable and customizable. Separate security template later. Recommended design decisions pending approval: primary offer per proposal in MVP, immutable versioning model, internal modular registry, declarative rule set, draft sample import, margin approval policy, quick/advanced UX, API names and phase sequencing.

Open source-code questions: exact current campaign/offer tables and API consumers; actual software estimation options and constants; latest tenancy/auth migration status; NorthStar frontend integration contracts; whether existing Thunderstaff subscription variant should be migrated to managed services or retained longer; actual consulting and AI Governance offer language and rates; whether audit should become another importable sample later. Do not assume these are resolved. No code or deployment changes are performed by this specification. No vendor prices, SLA values, labor coefficients or tenant rates are certified by this document. All fixture values are illustrative. Historical source documentation may differ from current repository state.

## 14. Source basis

- User-approved product direction from NorthStar conversation, 2026-12-05, and preceding MSP design discussion.
- Supplied `Proposer.txt`, sections Proposal templates, Campaigns, Discovery, Pricing, Adversarial review, MCP server and Migrations (especially lines 15–26, 36–49, 58–65, 103–108).
- Supplied `Northstar Tech Stack Inventory.md`, Nov 10 2026, Proposer and Sales-Funnel-Hub profiles (lines 64–92).
- Supplied `Northstar Sandbox Deployment Plan.md`, Nov 10 2026, Standards update and Auth (lines 29–43, 116–126).
- New architecture, interfaces, acceptance criteria and sample offer details are proposed design, not claims of existing implementation.
