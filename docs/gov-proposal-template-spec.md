# Gov proposal template — feature specification

**Date:** 2026-10-11

**Status:** Implemented, merged to `main` and deployed (`3737bdb`, 2026-10-11); see [validation report](gov-template-validation.md). This document is the specification as approved. Later changes are listed below.

**Note, 2026-12-05.** The Thunderstaff subscription variant is retired. What this document says about it describes removed behaviour; stored Thunderstaff drafts still load, export and revise.

**Scope:** One generic government-style proposal template, usable for any client or bid.

**Changes since this specification (as of 2026-11-11).** The template, its sections and its rules are unchanged. What changed around it:

- **Model path.** Gov is written through the Hermes `gov-writer` profile (WS8 and WS18, October 2026); there is no direct model provider, so "LLM provider" in sections 2 and 10 now means a Hermes profile.
- **Parallel sections (Phase A, 2026-10-24).** The writer makes one outline call, then one call per model-written section, `GOV_SECTION_WORKERS` at a time (default 4). A call is retried once after a retryable failure, never after a timeout; a section that still fails fails the write.
- **Price / cost.** The `price_cost` section is filled by code from the bid context's price items, or from one pricing call (`gov.cost`) when none are supplied. Section 8's rule that generation never alters the arithmetic still holds.
- **Review.** Every fresh Gov draft gets the one-pass adversarial review; its master revision may change only the narrative sections ([review spec](hermes-adversarial-review-swarm-spec.md)).
- **Incomplete drafts (section 7).** A draft with `[Input needed: ...]` placeholders still prints a "DRAFT" line on the cover, but the placeholder is now a blocking export check: the export returns 422 with the findings unless it is forced (`?force=true`).
- **Schema (section 10).** Alembic owns the Postgres schema since WS15 (2026-10-21); a new column needs a revision, not an idempotent startup step.
- **Presentation (section 9).** Gov exports keep their plain look; the document design system (WS13) and generated cover art apply to standard proposals only. A Gov export carries charts only when the proposal has a usable engine offer.

`README.md` describes current operation.

## 1. Product intent

Add a proposal template named **Gov**. It should produce the organized, evidence-based proposal that a federal evaluator or a private company experienced in government contracting would recognize: clear requirements, a credible technical approach, accountable delivery, relevant experience, and transparent pricing.

Gov is a presentation and writing profile. Selecting it does not mean the customer is a government agency, the work is a federal procurement, or a particular contract vehicle applies. A commercial project with ordinary discovery notes must work without a solicitation number, agency, or federal registration.

The competitive objective is to make the offer easy to evaluate and its strengths easy to substantiate. Do not promise awards or describe a generated document as automatically compliant, certified, or ready to submit to every federal solicitation.

User-facing description:

> Government-style structure with requirements mapping, technical approach, delivery plans, qualifications, and pricing. Use for public or private bids; tailor to any buyer instructions.

This specification defines the behavior and implementation boundaries. The original specification was committed separately before implementation.

## 2. Existing implementation and gaps

Repository inspection on 2026-10-11 found no Gov template.

| Area | Current behavior | Implication |
|---|---|---|
| Writer variants | `backend/app/services/variants/registry.py` registers `hoyack_consultative` and `thunderstaff_subscription`. Campaigns select a variant. | Reuse the existing business and pricing behavior; selecting a document style should not require a special campaign. |
| Variant contract | `backend/app/services/variants/base.py` carries agent identity, draft model, and writing rules. | It does not yet describe document sections or export layouts. |
| Proposal settings | `backend/app/models/proposal.py` and `backend/app/schemas/proposal.py` expose campaigns, pricing, and an `msa_template`, but no proposal-level format profile. | Add a separate persisted proposal template selection. An MSA selection is not a proposal format. |
| Draft schema and lifecycle | `ProposalDraft` in `backend/app/schemas/proposal_writer.py` contains fixed commercial fields. Draft loading, editing, regeneration, and finalization in `proposal_writer_service.py` validate against that shape. | Adding only a prompt would lose Gov-specific fields or fail to make them editable. |
| Writer routing | `run_proposal_writer` routes planning requests before campaign variants; Thunderstaff has its own writer and pricing path. | Gov must compose with those paths rather than accidentally changing the engagement or pricing method. |
| Rendering | `backend/app/services/document_service.py` hardcodes commercial headings and TOC entries for DOCX, Markdown, HTML preview, and PDF. | All document surfaces need a Gov section definition and consistent content. |
| Workspace | `frontend/src/main.tsx` contains the proposal settings and section editor; `frontend/src/api/client.ts` defines API types. | Add the selector and a Gov-aware editor using typed fields. |
| Integrations | `mcp-server/proposer_mcp/tools/proposals.py` exposes proposal creation and updates. | MCP users must be able to choose Gov as well. |
| Existing safeguards | Golden Hoyack tests, Thunderstaff tests, and planning tests cover current behavior. | Preserve existing defaults and financial results. |

## 3. Standards basis and interpretation

The following sources inform this design. The proposed outline, typography, tables, and workflow are product decisions, not a claim that federal rules prescribe this exact template.

- The Uniform Contract Format organizes **solicitations and contracts** into sections A–M. Gov should use that terminology when interpreting supplied requirements, not reproduce A–M as if it were a universal offeror response format. [FAR 15.204-1](https://www.acquisition.gov/far/15.204-1)
- In that format, Section L supplies proposal instructions and may prescribe separate administrative, management, technical, past-performance, or pricing parts; Section M identifies evaluation factors. Buyer instructions take precedence over Gov's default outline. [FAR 15.204-5](https://www.acquisition.gov/far/15.204-5)
- Evaluation is based on the stated factors. Technical capability, cost or price, relevant performance, strengths, and risks inform the design; relevant experience can include private-sector work. [FAR 15.305](https://www.acquisition.gov/far/15.305)
- Commercial product/service solicitations can use instructions covering offeror details, technical descriptions, price, amendment acknowledgments, representations, and conditional past-performance information. These are supported as applicable inputs, not mandatory fields for every Gov proposal. [FAR 52.212-1](https://www.acquisition.gov/far/52.212-1)
- Evaluation provisions can specify the relationship among technical, past-performance, and price factors, including treatment of options. Never invent their weights or priorities. [FAR 52.212-2](https://www.acquisition.gov/far/52.212-2)

Sources checked on 2026-10-11. For a real procurement, the supplied solicitation, amendments, and applicable buyer instructions determine the response requirements. Conflicting or unclear instructions become review items; the writer must not resolve them by guessing.

## 4. Scope of the first version

Included:

- A persisted **Proposal template** selector with **Default** and **Gov** choices on new and existing proposals.
- A versioned Gov section definition, writing instructions, structured draft, editable sections, and section regeneration.
- Optional bid context, requirements, evaluation criteria, qualifications, and past-performance inputs.
- Requirements mapping and visible missing-information tracking.
- Consistent Gov output in readable preview, Markdown, DOCX, and PDF.
- Integration with existing campaigns, implementation and planning engagements, and pricing calculators.
- A foundation for registering later profiles without another set of hardcoded UI/export headings.

Deferred:

- Specialized agency, vehicle, RFP, RFQ, sealed-bid, grant, SBIR/STTR, construction, or other bid-type templates.
- Opportunity discovery, SAM.gov integration, registration checks, clause applicability analysis, and automated bid submission.
- Automatic completion/signing of official forms or certifications.
- A visual template designer, arbitrary solicitation-driven layout generator, or automatic PDF solicitation parser.
- A packaged multi-volume submission with independent page limits, filenames, attachments, and price-separated files.
- New government cost-accounting, indirect-rate, or certified cost/pricing-data calculators.

V1 produces a combined proposal draft. If a buyer requires separate volumes, mandatory forms, a different outline, or unsupported layout rules, the workspace must identify the remaining manual tailoring. It must not label a combined export as satisfying those requirements.

## 5. Selection and user workflow

1. Create or open any proposal and choose **Gov** under **Proposal template**. Default retains today's campaign-based behavior.
2. Continue using existing notes, discovery answers, transcript inputs, campaigns, and pricing controls. Gov does not require federal-specific information to generate.
3. Optionally expand **Bid details** to enter buyer instructions and known bid information. Plain text and structured fields are sufficient for V1; do not require a new document ingestion system.
4. Generate a Gov draft. Show its sections in document order, with the same edit and regenerate affordances as the existing editor. Tables use structured row editors where needed.
5. Show **Review items** separately from the proposal body: missing facts, unsupported claims, unresolved assumptions, requirements without a response, and buyer instructions needing manual tailoring. Link each item to its field or section.
6. Preview and export the reviewed draft in the existing formats.

Changing the template after generation does not silently rewrite or relabel existing content. Display the saved draft's template and explain that regeneration is needed to apply the newly selected template. Keep the prior draft/run and generated documents accessible. Exports always use the saved draft's profile/version, not a newer proposal setting.

Gov must work with no attached campaign. Campaigns can supply scope, experience, and pricing guidance, but their sales voice and commercial heading instructions must not override the Gov structure or introduce unsupported claims.

## 6. Default proposal structure

Use stable section IDs internally; visible numbers are generated from the included sections. The following is the default combined-document outline.

| Order / stable ID | Heading | Required content and conditional behavior |
|---|---|---|
| Front matter / `cover` | Proposal cover | Proposal title; prepared for and prepared by; actual organization and contact details; date and version. Include solicitation/reference number, agency or prime contractor, and offer validity only when supplied. |
| Front matter / `contents` | Table of Contents | Actual included headings and correct references; page numbers in paginated formats. No commercial-template headings left behind. |
| 1 / `executive_summary` | Executive Summary | Buyer objective, proposed result, approach, strongest supported differentiators, and delivery confidence grounded in evidence. Keep concise; place it first. |
| 2 / `requirements_understanding` | Understanding of Requirements | Mission/business context, operating environment, scope, constraints, stakeholders, and desired outcomes. Reflect the buyer's vocabulary without calling every buyer “the Government.” |
| 3 / `requirements_matrix` | Requirements Traceability Matrix | Each known requirement, its source, response section, proposed evidence/deliverable, and coverage status. With solicitation context, this can be titled “Compliance and Requirements Matrix.” Coverage is not legal certification. |
| 4 / `technical_approach` | Technical Approach | How the work will be performed; work packages/methods; inputs and dependencies; outputs; tools or products where known; integration and verification approach; supported alternatives and tradeoffs. Apply to services or products, not just software. |
| 5 / `management_staffing` | Management and Staffing Plan | Responsibilities, governance, communication/reporting cadence, escalation, key roles, and teaming/subcontractor responsibilities if supplied. Distinguish proposed roles from named, committed staff. |
| 6 / `schedule_deliverables` | Schedule, Deliverables, and Acceptance | Period of performance or relative schedule; milestones, dependencies, deliverables, acceptance criteria, and responsible roles. Include transition/startup and handover where relevant. |
| 7 / `quality_risk` | Quality Assurance and Risk Management | Quality checks, measurable performance targets when supported, issue handling, and a risk register with mitigations and owners. Cover relevant data handling, security, accessibility, or continuity needs without inventing certifications. |
| 8 / `qualifications_past_performance` | Qualifications and Relevant Past Performance | Verified company capabilities and relevant examples, their context, work performed, results, and relevance. Clearly attribute company, personnel, or partner experience. Missing examples become review items, not fabricated case studies. |
| 9 / `price_cost` | Price / Cost Proposal | Pricing basis, line items or milestones, units/quantities where available, rates where appropriate, totals, periods/options if supplied, and basis of estimate. Use the existing authoritative pricing calculations. |
| 10 / `assumptions_exceptions` | Assumptions, Dependencies, and Exceptions | Explicit assumptions, buyer responsibilities, dependencies, exclusions, and deviations from known requirements. Distinguish scope assumptions from exceptions to buyer terms. Never silently claim unconditional agreement. |
| 11 / `administrative` | Administrative Information and Representations | Conditional: supplied offeror identifiers, bid contact, amendment list and acknowledgment status, required forms/representations checklist, and attachment references. Omit when inapplicable. |
| Appendix / `appendices` | Supporting Materials | Conditional: supplied resumes, detailed schedules, capability information, reference sheets, or selected contract attachment. List only materials actually available; track missing requested attachments internally. |

Core sections remain visible in an incomplete draft so gaps can be filled. An operator may explicitly mark a section inapplicable with a recorded reason; omit it from exports and update numbering and TOC. If it responds to a supplied requirement, retain an unresolved review item. Absence of evidence alone is not proof of inapplicability.

### Required structured tables

| Table | Columns |
|---|---|
| Requirements matrix | Requirement ID; source reference; requirement summary; evaluation factor if supplied; response section; evidence/deliverable; coverage (`addressed`, `partial`, `missing`, `not_applicable`). |
| Deliverables | ID; deliverable; requirement IDs; due date or relative milestone; responsible role; acceptance criteria; acceptance/review owner if known. |
| Risks | Risk; affected requirement or milestone; likelihood/impact if assessed; mitigation; responsible role. |
| Past performance | Project/customer; performer and role; dates; relevant scope; documented result; relevance; reference contact only when provided for use. |
| Pricing | Item ID; description; quantity/unit where applicable; rate/unit price where applicable; extended amount; period/option where applicable; assumptions. |

Source references should identify supplied notes, discovery answers, or buyer document sections. For an informal bid, local IDs such as `REQ-001` are valid; never invent a solicitation citation. Preserve supplied CLIN (Contract Line Item Number) identifiers; otherwise label entries “Item” or “Milestone.”

## 7. Optional inputs and missing information

Use a typed bid-context object, with no new field required merely to select Gov:

| Input group | Supported information |
|---|---|
| Opportunity | Buyer type (`unspecified`, `private`, `public`, `prime_contractor`), buyer name, project/reference/solicitation ID, due date with timezone, proposed period/place of performance, validity period if specified. |
| Instructions | Supplied submission instructions, required headings/volumes, page limits, formatting restrictions, evaluation factors and stated priorities, amendment references. Preserve source text. |
| Requirements | Requirement ID, text, source reference, related evaluation factor, and required deliverable/evidence. Generated extraction remains reviewable. |
| Offeror | Organization/contact information; UEI, CAGE, NAICS, business status, registration statements, and other identifiers only if supplied and applicable. Record provenance and verification date if provided. |
| Capabilities | Relevant experience, available team/roles, actual qualifications, past-performance examples, outcomes, and reference details authorized for inclusion. |
| Commercial details | Buyer payment instructions, requested price schedule, supplied base/option periods, warranties, assumptions, and proposed exceptions. |

The profile must never manufacture registrations, set-aside eligibility, security clearances, certifications, customers, contracts, reference contacts, contract numbers, metrics, or amendment acknowledgments. Do not infer agreement to terms or a signature from the presence of a person's name.

Known facts, proposed approaches, assumptions, and missing information remain distinct in stored output. Use explicit draft placeholders such as `[Input needed: relevant project example]` where necessary. Missing optional federal data is omitted rather than generating a page of blank federal fields for a commercial bid.

The workspace can export incomplete work as a clearly labeled draft. Unresolved placeholders or required-data gaps must retain a visible draft designation in the exported document. Internal prompts, source excerpts, research plans, and review notes are not automatically appended to the client-facing proposal. Generation failure or absence of a valid Gov draft must not produce a polished fallback document using commercial placeholder text.

## 8. Writing, pricing, and contract rules

### Writing for evaluation

- Use formal, direct, specific language and short numbered subsections. Avoid generic sales copy, unsupported superlatives, and blanket compliance claims.
- Explain the response through requirement → approach → deliverable → acceptance/evidence → buyer benefit. Use supplied evaluation criteria to prioritize the response; do not invent scoring weights or a selection method.
- Make differentiators concrete and evidenced. If quantified benefits are estimates, label their basis and assumptions.
- Keep the scope, staffing, schedule, price, and acceptance statements consistent. Proposed dates or service levels must remain proposed until supplied or approved.
- Reuse discovery evidence without exposing internal campaign instructions, adversarial notes, or pricing strategy.
- The profile changes structure and tone, not the actual bidder identity. Do not force a founder signature or first-person sales closing into the executive summary.

### Pricing and MSA behavior

- Gov is not a new pricing method. Preserve the selected calculator and its supported commercial basis, including planning fixed-price quotes and Thunderstaff subscription pricing.
- Format approved/calculated figures deterministically. Generation and section regeneration must not alter arithmetic, fabricate cost categories, relabel subscription charges as labor charges, or represent a commercial estimate as certified cost data.
- Use supplied base/option periods and line-item numbering where available. Keep optional amounts distinguishable from the base amount; any combined total must state what it includes.
- Gov must not automatically insert the existing commercial deposit, weekly billing, auto-renewal, or MSA acceptance language solely because a default writer uses it. Preserve applicable explicitly selected terms; identify conflicts with supplied buyer instructions for review.
- Add a profile-level contract-attachment policy: Gov defaults to no MSA attachment, with explicit opt-in to attach the selected MSA when appropriate. Preserve the existing `msa_template` choice when switching profiles; suppress attachment by policy rather than deleting or editing it. Default proposals retain existing behavior.
- Never rewrite the legal language in an attached MSA. Required buyer forms, acknowledgments, and signatures remain operator-supplied materials.
- Existing `hide_scope_limitations` must not silently hide Gov's assumptions and exceptions. Use explicit Gov section applicability controls. Existing contact masking must still apply; if it removes buyer-required offeror details, show the resulting gap.

## 9. Presentation and export contract

Use a restrained, evaluator-friendly layout: US Letter pages, one-inch margins, 11-point Arial body text, clear numbered headings, readable tables, and page numbers. These are configurable template defaults, not universal federal formatting requirements. Do not use decorative graphics, unsupported seals, or automatic proprietary/CUI/classification markings. Preserve supplied authorized legends when requested.

Use real heading styles and tables in DOCX and corresponding semantic headings/tables in HTML. Repeat long table headers, prevent clipped text, and avoid excessive whitespace or a forced full page per section. PDF and DOCX should carry proposal identification and consistent version/date metadata. TOC entries must match the actual sections; Markdown uses heading anchors rather than page numbers.

All output formats must use the same ordered content and authoritative prices. Do not independently ask the model to recreate the proposal for each export. Handle Gov headings in TOC construction, page estimation, and PDF layout extraction instead of relying on today's commercial heading constants.

Supplied buyer formatting instructions are recorded and surfaced. V1 must show any unsupported constraint as a manual tailoring item; it does not automatically assert page-limit compliance. Independent volumes and solicitation-specific layouts remain later work.

## 10. Proposed technical design

### Separate document profile from commercial variant

Add `proposal_template` to proposal create/update/read and persistence with allowed initial values `default` and `gov`; default and backfill to `default`. Explicit unknown values fail validation. Expose the setting through the typed frontend client and MCP proposal tools. The profile name is unrelated to the LLM provider or Hermes model profile.

Keep campaign-selected variants and engagement/pricing routing as the source of business logic. Add a small document-profile registry with key, label, version, section definitions, writing rules, draft model, and rendering policy. Register Gov as the first additional profile. Do not require a Gov campaign or repurpose `msa_template` to store this choice.

Resolve the commercial variant and engagement first to obtain scope and authoritative pricing. For Gov, compose a structured Gov draft from the same evidence and computed pricing rather than passing a finished commercial narrative through a cosmetic heading replacement. This can reuse existing scope/pricing services; it must bypass commercial-only finalizers and signatures. The Default execution path stays unchanged.

### Storage and draft contract

- Store bid-context input in a proposal-scoped, schema-validated object (a JSON text column is compatible with the existing persistence style). Expose a typed object in the API. Snapshot it into generation inputs.
- Use a versioned `GovProposalDraft` with `template_key`, `template_version`, stable-ID sections, structured tables, source references, pricing reference/snapshot, assumptions, and review items. Do not add Gov-only required fields to the legacy `ProposalDraft` schema.
- A section records its ID, title, content/table payload, applicability, and evidence references. Review items record type, severity, related field/section/requirement, explanation, and resolution state. A template registry defines allowed section IDs and ordering; model output cannot silently remove required sections.
- Draft loading, API response schemas, saving, finalization, regeneration, preview, and export dispatch by the saved draft discriminator. Untagged historical outputs follow the existing legacy path. Unsupported stored versions produce an explicit error rather than losing unknown fields.
- Persist profile/version, resolved commercial variant, engagement, input snapshot, and pricing source with each run. Editing and regeneration preserve previous versions and unrelated sections; changing pricing triggers consistency review of schedule and narrative figures.
- Template changes affect future generation. A stored Gov draft must still be readable/exportable after selecting Default, and vice versa. Do not destructively convert existing drafts during a settings update or migration.
- Adding columns must work for existing SQLite and PostgreSQL databases and be idempotent, following `backend/app/core/db.py` conventions.

### Implementation touchpoints

| Surface | Planned work |
|---|---|
| Proposal models/schemas/routes | Persist profile, typed optional context, attachment policy; validate updates without changing old defaults. |
| New profile definitions and Gov schemas | Centralize section metadata, structured response shape, and Gov writing rules. |
| Writer orchestration and existing pricing services | Apply Gov after resolving business/engagement behavior; preserve authoritative numbers and input provenance. |
| Draft read/edit/regenerate services and route schemas | Dispatch by stored draft type; retain Gov tables and metadata; support targeted editing and regeneration. |
| Document service | Render Gov cover, ordered sections, tables, TOC, and attachment policy in all formats. |
| Frontend workspace and API client | Selector, optional bid details, Gov editor, review items, and accurate saved-draft/template state. |
| MCP tools | Pass through profile/context and support Gov draft operations with the same validation as the UI. |
| Tests | Add Gov lifecycle/export coverage and preserve current Hoyack, planning, Thunderstaff, and MCP behavior. |

Future specific government profiles should reuse section definitions and override writing instructions, order, and applicability. Do not build a general template-authoring product in this phase.

## 11. Acceptance criteria

| ID | Scenario | Expected result |
|---|---|---|
| GOV-01 | Select Gov on a private-client proposal with only discovery notes. | Generates the Gov outline without requiring or inventing federal identifiers. |
| GOV-02 | Create/update using UI, API, or MCP; reopen the proposal. | Gov selection and optional context persist; invalid explicit template keys are rejected. |
| GOV-03 | Supply requirements and evaluation factors. | Matrix preserves source IDs, links to real response sections, and exposes missing/partial coverage without inventing weights or claiming certification. |
| GOV-04 | Provide no past performance, UEI, clearance, or certification. | No fabricated credentials or examples; relevant missing evidence becomes review items; irrelevant federal fields are omitted. |
| GOV-05 | Provide verified commercial, personnel, or partner experience. | Attributes each example accurately and explains relevance without presenting it as an invented federal contract. |
| GOV-06 | Use ordinary, planning/audit, or Thunderstaff pricing with Gov. | The profile changes presentation while preserving scope and calculator figures; no accidental switch to a different pricing basis. |
| GOV-07 | Save an edit and regenerate one Gov narrative section. | All Gov data survive reload; unrelated sections and pricing remain intact; prior version remains available. |
| GOV-08 | Switch Default ↔ Gov after a draft exists. | Existing draft stays in its recorded format until new generation; export uses the saved format and no fields disappear. |
| GOV-09 | Export the same Gov draft as HTML preview, Markdown, DOCX, and PDF. | Same substantive content, section ordering, prices, conditional omissions, and attachment policy; correct TOC and readable tables. |
| GOV-10 | Gov uses default proposal MSA settings. | No automatic MSA/deposit language; an explicit attachment opt-in includes the selected MSA without editing its legal text. |
| GOV-11 | Buyer requires separate volumes, a mandatory form, or unsupported formatting. | Manual tailoring items are visible; the combined document is not labeled compliant or submission-ready. |
| GOV-12 | Draft has missing required evidence/placeholders, or generation fails. | Incomplete output stays visibly a draft; failed/missing output does not fall back to a polished commercial document. |
| GOV-13 | Existing Default proposals and old stored runs are opened/regenerated/exported. | Current schemas, prompts, pricing behavior, and existing golden expectations continue to work. |
| GOV-14 | Initialize an existing SQLite or PostgreSQL installation twice. | New settings are added safely; old proposals default to Default; migrations remain idempotent. |
| GOV-15 | Supplied requirements conflict with assumptions, contact masking, or omitted sections. | Conflict remains a linked review item; no silent blanket-compliance statement or automatic acknowledgment is generated. |

Implementation verification should include deterministic lifecycle and renderer tests, pricing regression checks, and a visual review of one private-client sample and one solicitation-informed sample. Inspect paginated outputs for clipping, section numbering, TOC accuracy, and placeholders. Use a mocked writer for repeatable structural tests and a small manual generation review to assess evidence quality and tone.

## 12. Completion definition

The feature is complete when a user can select **Gov** for any existing or new proposal, generate and edit a recognizable government-style document, see and resolve material information gaps, and export consistent files without losing current pricing or legacy behavior. Specialized bid profiles remain separate follow-on features.
