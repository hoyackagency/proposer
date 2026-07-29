<p align="center"><strong>HOYACK LLC</strong><br/>118 Broadway, Suite 221 · San Antonio, Texas 78205<br/>brandon@hoyack.com · (210) 639-8324 · www.hoyack.com</p>

---

# Territory Harness
## Proposal for Johnson Commercial

| | |
|---|---|
| **Prepared by** | Brandon Cross, CEO — Hoyack LLC |
| **Prepared for** | Johnson Commercial — San Antonio, TX |
| **Date** | July 28, 2026 |
| **Version** | 3.0 — Amortized Managed Services |
| **Valid through** | August 27, 2026 |

---

# Table of Contents

1. [Overview & Objectives](#1-overview--objectives)
2. [Issues You Face](#2-issues-you-face)
3. [Solutions That Define Success](#3-solutions-that-define-success)
4. [Scope of Work](#4-scope-of-work)
5. [Scope Limitations](#5-scope-limitations)
6. [Pricing](#6-pricing)
7. [Executive Summary](#7-executive-summary)
8. [Master Services Agreement](#8-master-services-agreement)

---

# 1. Overview & Objectives

Johnson Commercial has a valuable sales opportunity hidden across public records, property websites, permit systems, and disconnected research steps. The objective of the Territory Harness is to turn those fragmented signals into a controlled, auditable operating system for territory development. Instead of asking sales representatives to manually identify aging multifamily properties, monitor new construction, verify gym amenities, locate decision-makers, and assemble outreach lists, the harness organizes that work into repeatable, evidence-backed workflows with every lead traceable to its source.

The engagement covers three connected phases. **Phase 1** establishes the data foundation: ingesting records from eight named county appraisal sources, identifying multifamily and student-housing properties that meet the agreed age thresholds, resolving duplicate property identities, determining gym-amenity status, enriching management and contact information, and presenting results through the Territory Map and Remediation Queue views. Phase 1 must pass a real-data acceptance review before later workflows roll out.

**Phase 2** adds early-stage construction intelligence through TDLR TABS and seven named municipal permit sources — associating registrations and permits, classifying project stage, assessing gym plausibility, and enriching the appropriate architect, contractor, owner, or property-management contacts. **Phase 3** connects validated intelligence to evidence-gated outreach, direct-mail exports, engagement scoring, geographically organized dialer queues, CRM handoffs, reporting, field-mode functionality, and Hermes operator controls.

Because Hoyack has already built the core infrastructure for this exact use case — the Huntsman lead-management pipeline, the Painfunnel enrichment engine, and the Territory Harness companion UI — the full three-phase system can be delivered in approximately 15 weeks. There is no large upfront build fee. Instead, the build cost is fully amortized into a low, flat monthly managed services fee, giving Johnson a predictable operating expense from day one with a day-one commitment of just **$750**.

---

# 2. Issues You Face

Johnson Commercial's territory opportunity is spread across sources that were not designed to work together. County appraisal records can identify properties and construction dates, but they do not consistently confirm gym amenities or reveal the right management contact. Property websites and listing services may provide amenity evidence, but names, addresses, ownership records, and management relationships can differ across sources. TDLR registrations and municipal permits can surface new projects, but the records vary by jurisdiction and may not clearly show whether a gym is planned or who currently influences the project.

That fragmentation creates a timing problem. Retrofit opportunities remain invisible because no current territory inventory consistently applies the seven-year multifamily and five-year student-housing thresholds. New projects may not reach the sales team until equipment decisions are already underway. Even when a promising record is found, a representative still has to reconcile the property identity, verify the evidence, find a relevant person, and decide whether the lead is ready for outreach — a research burden that consumes hours per lead.

The source environment also creates operational risk. The engagement depends on eight county appraisal sources, TDLR TABS, and seven municipal permit sources, each of which may change formats, restrict automation, omit fields, or become temporarily unavailable. Contact enrichment introduces a different form of uncertainty: ownership, management, architect, contractor, and individual-contact relationships can be ambiguous. Treating every match as certain would create weak handoffs and reduce trust in the system.

Several downstream interfaces must also be confirmed. Johnson's CRM, dialer, direct-mail vendor, Smartlead account, and supported integration methods have not yet been finalized. Those decisions affect whether a handoff uses an API, a controlled export, or another supported method.

---

# 3. Solutions That Define Success

Success begins with a shared harness foundation that supports the complete three-phase engagement. Hoyack will establish the runtime environment, deployment structure, access controls, encryption baseline, audit logging, and operator visibility needed for the named workflows and application views.

**Phase 1** creates the retrofit territory foundation. Hoyack will configure the CAD Ingestion Connector for Bexar, El Paso, Hidalgo, Cameron, Webb, Lubbock, Midland, and Ector county appraisal sources. The apartment-discovery workflow will cross-reference available records, normalize property identities, resolve duplicates, and apply the seven-year multifamily and five-year student-housing age rules. Quarterly aged-in logic will identify properties newly entering the target cohort. The Amenity Sweep Connector will evaluate supported public-web evidence and retain source references so a gym status can be reviewed rather than accepted as an unexplained model conclusion.

Property-management and contact enrichment will use confidence-aware matching via the Painfunnel Enrichment Connector. Where evidence is sufficient, the workflow will associate the likely management organization and available contact channels. Where records are incomplete or contradictory, the lead will enter the Remediation Queue with its missing or uncertain fields identified.

A formal **Phase 1 acceptance review** will use real territory data to test source access, matching, deduplication, age classification, amenity evidence, enrichment confidence, remediation behavior, and the lean application views. The working validation targets are: at least 95% enumeration of qualifying parcels available through the approved sources; amenity resolution for at least 90% of those records; and at least 85% precision in a defined spot-check of gym-confirmed properties. These are measurement targets, not warranties, and will be interpreted against documented source limitations.

After Phase 1 acceptance, **Phase 2** adds the new-build watcher. The TDLR TABS Poller and Municipal Permit Portal Connector will be activated. Available project registrations and permits will be normalized and associated, with project stage represented as registered, permitted, or under construction when the records support that conclusion. A gym-plausibility model will help prioritize review while evidence and confidence status remain visible. Median detection within 14 days of an available TABS registration will be treated as a validation target.

**Phase 3** converts accepted intelligence into safer sales handoffs. Evidence contracts govern whether a record is ready for outreach. The included connectors cover Smartlead sequence provisioning, a direct-mail cohort export, engagement scoring with configurable time decay, geographically organized dialer queues, route optimization, CRM or export handoff, reporting, monitoring, and Hermes operator controls. Hoyack will also deliver the required nine-view companion interface and field-mode PWA.

---

# 4. Scope of Work

The Territory Harness is built on **15 connectors** — one per distinct integration type, regardless of how many county sources, portal instances, or configuration variants each connector serves. The CAD Ingestion Connector, for example, handles all eight counties through a single adapter with per-county configuration; it is one connector, not eight.

| # | Connector | Complexity | Phase | Description |
|---|---|---|---|---|
| 1 | CAD Ingestion Connector | High | 1 | Single adapter, 8 county appraisal configurations (Bexar, El Paso, Hidalgo, Cameron, Webb, Lubbock, Midland, Ector) |
| 2 | Amenity Sweep Connector | High | 1 | Firecrawl + Google Places + listing-site scrape; source-URL and timestamp retention |
| 3 | Identity Resolution Engine | Medium | 1 | Property deduplication and normalization across county sources |
| 4 | Painfunnel Enrichment Connector | High | 1–3 | Huntsman/Painfunnel integration; evidence contracts; confidence scoring |
| 5 | Apartment Discovery Skill | Medium | 1 | TAA + ApartmentList + CAD cross-reference Hermes skill |
| 6 | TDLR TABS Poller | Low | 2 | Weekly poll, territory-filtered; new-build registration alerts |
| 7 | Municipal Permit Portal Connector | High | 2 | Single adapter, 7 portal configurations (San Antonio, El Paso, McAllen, Brownsville, Laredo, Lubbock, Midland/Odessa) |
| 8 | Smartlead Outreach Connector | Medium | 3 | Email sequence provisioning; segment × stage targeting |
| 9 | Direct Mail Export Connector | Low | 3 | Cohort CSV export for mail vendor |
| 10 | Engagement Scoring Engine | Medium | 3 | Time-decay scoring; configurable weights; open/reply/call signal ingestion |
| 11 | Dialer Queue Builder | Medium | 3 | Metro-cluster batching; route optimization; trip summary export |
| 12 | CRM / Export Handoff Connector | Low | 3 | CSV + API push (format per D-3) |
| 13 | Territory Harness Companion UI | High | 1–3 | All 9 required views: Territory Map, Pipeline Board, Remediation Queue, Dialer Queue, Campaigns, Reports, Admin, Field Mode, Hermes Panel |
| 14 | Hermes Agent Panel | High | 3 | Live Huntsman API wiring; territory skills; natural-language operator control |
| 15 | Reporting Dashboard | Medium | 3 | Operator view (coverage, funnel, detection lead time, per-lead cost) + Client view |
| | **Total: 15 connectors** | | | |

**Setup task included in the setup fee:**

| Task | Description |
|---|---|
| Environment & deployment configuration | Runtime environment, hosting, CI/CD, access controls, encryption, audit logging |

**Open items to resolve at kickoff (none block proposal acceptance):**

| # | Item | Impact |
|---|---|---|
| D-1 | Final county list confirmation | Scopes CAD Ingestion Connector county configurations |
| D-2 | Dialer system — API push or CSV export? | Shapes Dialer Queue Builder export format |
| D-3 | CRM system and preferred integration format | Shapes CRM / Export Handoff Connector |
| D-4 | Direct mail vendor selection | Shapes Direct Mail Export Connector format |
| D-5 | Smartlead seat provisioning and credentials | Required before Phase 3 sequences go live |

---

# 5. Scope Limitations

CoStar scraping and automation of authenticated commercial data platforms are not included. Johnson Commercial's downstream bidding, specification, sales, and installation processes remain outside Hoyack's scope. The engagement includes CRM and sales handoffs where supported; it does not include CRM replacement, historical migration, or bulk cleansing of existing sales records. Coverage is limited to the named Texas territory and approved sources — non-Texas expansion requires separate approval. Consumer-facing and B2C marketing are not included. Field Mode will be delivered as a progressive web application; native iOS and Android applications are not included. The harness generates the direct-mail cohort export, but printing, postage, fulfillment, and vendor operation remain Johnson Commercial's responsibility.

Third-party subscription, API, usage, telephony, email, mapping, hosting, and data-license charges are not included in the project estimate unless specifically approved in writing. Automated access cannot be guaranteed for public portals that impose CAPTCHAs, authentication requirements, rate limits, or automation restrictions; supported connector maintenance is included in the managed services fee, but inaccessible sources may require an agreed alternative. Hoyack does not provide legal advice concerning privacy, outreach consent, public-record use, or third-party vendor terms of service. Email deliverability, replies, meetings, bids, revenue, and sales conversion are not guaranteed. One controlled iteration turn is included across each delivery unit; additional iterations require separate approval.

---

# 6. Pricing

## 6.1 Pricing Model

The Territory Harness is priced as a **Managed AI Harness** subscription: a one-time setup fee to establish the environment, followed by a flat monthly managed services fee that covers both the ongoing operation of all 15 connectors and the amortized cost of building them.

There is no large upfront build fee. Because Hoyack has already built the core infrastructure for this exact use case — the Huntsman lead-management pipeline, the Painfunnel enrichment engine, and the Territory Harness companion UI — the remaining completion effort is approximately 20–30 hours at a blended rate of **$75/hour** (reflecting specialized connector and infrastructure work). That cost is amortized into the monthly fee over the selected commitment term, so Johnson's day-one commitment is simply the environment setup fee.

The monthly managed services fee has two components: a **base managed rate** (15% of the full connector build value per month, covering monitoring, maintenance, exception triage, model updates, and break/fix remediation) plus an **amortized build component** (the remaining build cost spread evenly over the commitment term). Both components are presented as a single flat monthly line item.

## 6.2 Pricing Table

| Term | **Setup Fee (Day 1)** | Monthly Fee | Annual Billing (10% off) | Contract Total |
|---|---|---|---|---|
| **12 months** | **$750** | $2,400/mo | $2,150/mo | $29,550 |
| **24 months** ⭐ | **$750** | $2,325/mo | $2,100/mo | $56,550 |
| **36 months** | **$750** | $2,300/mo | $2,075/mo | $83,550 |

> ⭐ **The 24-month term is recommended.** The day-one commitment is $750. The monthly fee of $2,325 is 37% of a loaded SDR's monthly cost — and unlike an SDR, the harness runs continuously, covers the entire territory, and never misses a TABS registration.

## 6.3 How the Monthly Fee Is Computed

The fee is built from two transparent components, shown here for the 24-month term:

| Component | Calculation | Monthly Amount |
|---|---|---|
| Base managed services | 15% × $15,000 full build value ÷ 12 | $2,250 |
| Amortized build cost | $1,875 actual build cost ÷ 24 months | $78 |
| **Total (rounded)** | | **$2,325/mo** |

The **full build value** is the market-rate cost of 15 connectors at $1,000 each ($15,000). The **actual build cost** is 25 hours at $75/hour ($1,875) — reflecting the pre-built infrastructure Hoyack brings to this engagement. The amortized component is small precisely because the infrastructure already exists; the base managed rate is the dominant and ongoing component, reflecting the real cost of keeping 15 connectors healthy across 15+ data sources.

## 6.4 Payment Schedule

| Milestone | Amount | Timing |
|---|---|---|
| Contract execution | $750 setup fee | Due at signing |
| Monthly managed services | $2,325/mo (or $2,100/mo annual) | Begins 30 days after contract execution |

There are no milestone invoices, no hourly billing, and no variable charges. Johnson receives one invoice per month for a fixed amount. Additional work outside the named connector scope requires a written Change Order before Hoyack expands beyond the agreed delivery units.

## 6.5 The SDR Comparison

The Territory Harness is priced at a fraction of the cost of one human SDR, while delivering capabilities no SDR can replicate.

| | Human SDR | Territory Harness (24-mo) |
|---|---|---|
| Monthly cost | ~$6,250/mo | **$2,325/mo** |
| Day-one commitment | First month's salary + recruiting | **$750** |
| Territory coverage | Partial — depends on rep initiative | Complete — every qualifying parcel enumerated |
| New-build detection | Reactive — hears about projects after the fact | Proactive — TABS alert within 14 days of registration |
| Working hours | 40 hrs/week, business hours only | Continuous — sweeps run nightly and weekly |
| Lead enrichment | Manual research, 1–3 hrs per lead | Automated — Painfunnel enrichment in minutes |
| Geographic batching | Ad hoc | Algorithmic — metro-cluster route optimization |
| Audit trail | None | Full evidence chain per lead, per field |
| Scalability | Hire another SDR | Add counties via configuration |

The Territory Harness costs **37% of one SDR** per month. The day-one commitment of $750 is less than two hours of a loaded SDR's time.

## 6.6 ROI Sensitivity (24-Month Term)

Year 1 total cost on the 24-month term: $750 setup + ($2,325 × 12 months) = **$28,650**.

| Scenario | Bids Influenced / Year | Avg. Equipment Revenue | Annual Revenue Influenced | Year 1 Harness Cost | Year 1 ROI |
|---|---|---|---|---|---|
| Conservative | 4 | $60,000 | $240,000 | $28,650 | 738% |
| Base | 8 | $90,000 | $720,000 | $28,650 | 2,413% |
| Optimistic | 15 | $120,000 | $1,800,000 | $28,650 | 6,183% |

*Revenue influenced is gross equipment revenue on bids where the harness delivered the lead. Win rate, margin, and sales execution are Johnson's downstream variables.*

## 6.7 What Is Included in Managed Services

The monthly fee covers the full operational lifecycle of all 15 connectors. **Monitoring and exception triage:** every connector is monitored continuously; when a portal adapter fails, a CAD source changes its schema, or an enrichment job errors, Hoyack triages and resolves it — typically within one business day. **Model and dependency updates:** the LLM models powering enrichment, classification, and the Hermes agent are updated as better options become available. **Break/fix remediation:** if a connector breaks due to an upstream change (a permit portal redesigns its UI, a CAD changes its export format), the fix is included — no separate billing. **Mission Control visibility:** the Territory Harness UI provides full operator visibility into system health, portal freshness, enrichment queue depth, evidence contract pass rates, and per-lead cost tracking.

---

# 7. Executive Summary

Thank you to the Johnson Commercial team for the opportunity to propose the Territory Harness. Hoyack is the right partner for this project because we will approach it as a controlled business system grounded in Johnson's real territory workflow — not as a collection of automations built on untested data.

The upside is practical and significant. Public appraisal records, project registrations, permits, property websites, and contact sources already contain signals that can help Johnson identify retrofit opportunities and engage new construction earlier. The problem is that those signals are fragmented, inconsistent, and expensive for sales representatives to assemble manually. The Territory Harness turns them into structured, evidence-backed records that can be reviewed, prioritized, and handed to the sales team with far less research friction.

The approved scope delivers the full three-phase system across 15 connectors: eight county appraisal configurations; apartment discovery and cross-referencing; identity resolution; amenity and contact enrichment; age-based retrofit classification; TDLR and seven municipal permit configurations; project-stage and gym-plausibility analysis; evidence-gated outreach; direct-mail exports; engagement scoring; route-aware dialer queues; CRM handoffs; reporting; nine required application views; field-mode PWA functionality; and Hermes operator controls.

Because Hoyack has already built the core infrastructure for this exact use case, the complete system can be delivered in approximately 15 weeks — and the build cost is fully amortized into a flat monthly fee. The day-one commitment is **$750**. The monthly managed fee of **$2,325** is 37% of a loaded SDR's monthly cost. The harness needs to influence a single bid per year to cover its own annual cost several times over.

To start: approve this proposal, authorize the $750 setup fee, and schedule the kickoff session so we can confirm the county sources, required accounts, integration methods, and Phase 1 acceptance criteria.

— Brandon Cross, CEO, Hoyack LLC
brandon@hoyack.com · (210) 639-8324 · https://calendly.com/hoyack

---

# 8. Master Services Agreement

This Master Services Agreement (the "Agreement"), dated as of \_\_\_\_\_\_\_\_\_\_\_ (the "Effective Date"), is by and between Hoyack LLC, a Texas LLC with offices located at 118 Broadway, #221, San Antonio TX 78205 ("Hoyack"), and Johnson Commercial, a \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ with offices located at \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ ("Customer").

**WHEREAS**, Customer desires to have software developed and operated by Hoyack; and **WHEREAS**, Hoyack represents that it has the expertise to develop and operate such software; and **WHEREAS**, Hoyack desires to develop and operate the software for Customer upon the terms and conditions hereinafter set forth; **NOW, THEREFORE**, in consideration of the mutual covenants and promises herein set forth, the parties hereby agree as follows:

## 1. Definitions

**"Product"** means the software, connectors, workflows, integrations, and application views to be developed and operated by Hoyack pursuant to this Agreement in accordance with the Statement of Work, together with documentation and any ancillary materials. **"Statement of Work"** means the descriptions of services and specifications set forth in Sections 1–6 of this proposal, incorporated herein, together with any additional specifications or modifications agreed to in writing by the parties. **"Intellectual Property"** means all intellectual property other than the Development Tools owned by Hoyack prior to the Effective Date or licensed to Hoyack by a third party and used in the development of the Product.

## 2. Terms and Conditions

**2.1 Development and Operation of the Product.** Customer hereby retains Hoyack to design, develop, and operate the Product in accordance with the Statement of Work. Hoyack shall be responsible for delivering and performing only those services specifically identified in the Statement of Work. Any modifications shall be pursuant to the Change Order process set forth in Section 2.2.

**2.2 Change Orders.** In the event Customer desires to make any modifications to the Statement of Work or a deliverable, Customer must provide a detailed change order in writing (email, certified letter, or via tools provided by Hoyack). If, at the sole discretion of Hoyack, a Change Order is deemed outside the scope of the Statement of Work or would cause additional expense or delay, consent of both parties is required and additional fees may be incurred. In the event of a conflict between the terms of this Agreement and a Change Order, the terms of this Agreement shall govern.

**2.3 Support and Maintenance.** Ongoing monitoring, exception triage, model updates, and break/fix remediation are included in the monthly managed services fee as described in Section 6.7. Any support, maintenance, or new capabilities beyond that scope shall be contracted under a separate agreement or Change Order.

**2.4 Client Responsibilities.** Customer agrees to perform all tasks assigned to Customer in the Statement of Work and to provide all assistance and cooperation required for timely completion, including providing credentials, accounts, and test access for the systems identified in Section 4. Hoyack shall not be deemed in breach of this Agreement in the event Hoyack's failure to meet its responsibilities is caused by Customer's failure to meet its responsibilities. In the event of any such failure or delay by Customer, all of Hoyack's time frames and milestones shall be extended by the product of the number of days of Customer's failure multiplied by two (2), and Customer shall continue to make timely payments as if all schedules had been met by Hoyack.

**2.5 Project Managers.** Customer and Hoyack shall each assign a Project Manager responsible for managing day-to-day activities, serving as liaisons between the parties, assigning personnel, and authorizing Change Orders.

**2.6 Assignment of Project.** Hoyack reserves the right to assign subcontractors to this project to ensure that the terms of this Agreement are met and to ensure on-time completion.

**2.7 Marketing.** Customer hereby grants Hoyack the right to use the name and service marks of Customer in its marketing materials, including naming Customer as a client of Hoyack and providing a brief scope of services. Either party may elect to issue a press release related to this Agreement, subject to the other party's written approval, which shall not be unreasonably withheld.

## 3. Fees, Expenses, and Payment

**3.1 Expenses.** Customer shall reimburse Hoyack for reasonable expenses incurred in rendering professional services, including transportation, lodging, mileage, meals, and materials. Hoyack shall obtain Customer's prior written authorization before incurring any individual expense not specified in the Statement of Work. All expense reimbursements shall be made at Hoyack's direct out-of-pocket costs, without markup.

**3.2 Fees.** Customer agrees to pay Hoyack for its services as set forth in Section 6.4 of this proposal. The $750 setup fee is due at contract execution. The monthly managed services fee begins 30 days after contract execution and is invoiced monthly in advance.

**3.3 Taxes.** Customer shall pay, reimburse, and/or hold Hoyack harmless for all sales, use, transfer, privilege, tariffs, excise, and all other taxes and duties, whether international, national, state, or local, however designated except income taxes, which are levied or imposed by reason of the performance of services under this Agreement.

**3.4 No Deduction or Setoff; Late Payments.** Customer shall pay all amounts due under this Agreement without setoff, deduction, recoupment, or withholding of any kind. Hoyack may charge interest on past-due amounts at the rate of 1.5% per month calculated daily and compounded monthly, or if lower, the highest rate permitted under applicable law. Customer shall reimburse Hoyack for all reasonable costs incurred in collecting any late payments or interest, including attorneys' fees, court costs, and collection agency fees. If such failure continues for fifteen days following written notice thereof, Hoyack may suspend performance of the services until all past-due amounts and interest thereon have been paid.

## 4. Intellectual Property Rights and License

**4.1 Deliverables.** All Customer data, custom configurations, and bespoke code developed specifically for Customer pursuant to this Agreement (collectively, the "Deliverables") shall belong exclusively to Customer and shall be deemed "works made for hire." To the extent the Deliverables are not deemed "works made for hire" under applicable law, Hoyack hereby irrevocably assigns and transfers to Customer all right, title, and interest in and to the Deliverables.

**4.2 Hoyack Intellectual Property.** The Huntsman lead-management pipeline, the Painfunnel enrichment engine, the Territory Harness application framework, connector adapter libraries, and all other software, methodologies, processes, and tools created, adapted, or used by Hoyack in its business generally (collectively, the "Development Tools") shall be and remain the sole property of Hoyack. Customer shall have no interest in or claim to the Development Tools except as necessary to exercise its rights in the Deliverables. Subject to Customer's payment obligations, Hoyack grants Customer a non-exclusive, non-transferable license to use the Development Tools as incorporated into the Product for Customer's internal business purposes during the term of the managed services relationship.

**4.3 Data Ownership.** All property records, lead records, evidence chains, enrichment outputs, and exports produced by the harness from Customer's territory data are Customer's property. Hoyack will provide a full data export in a standard format upon request or upon termination of the managed services relationship.

## 5. Confidentiality

Each party agrees to hold in confidence and not to disclose to any third party any Confidential Information of the other party, using the same degree of care it uses to protect its own confidential information, but no less than reasonable care. "Confidential Information" means any information disclosed by one party to the other that is designated as confidential or that reasonably should be understood to be confidential given the nature of the information and the circumstances of disclosure. This obligation does not apply to information that is or becomes publicly known through no breach of this Agreement, was rightfully known before receipt from the disclosing party, or is required to be disclosed by law or court order.

## 6. Limitation of Liability

In no event shall either party be liable for any indirect, incidental, special, exemplary, or consequential damages, including lost profits, loss of data, or loss of goodwill, arising out of or in connection with this Agreement, even if such party has been advised of the possibility of such damages. Hoyack's total cumulative liability arising out of or related to this Agreement shall not exceed the total fees paid by Customer to Hoyack in the twelve months preceding the claim. The foregoing limitations shall not apply to Customer's payment obligations or to either party's indemnification obligations.

## 7. Term and Termination

This Agreement commences on the Effective Date and continues for the selected commitment term (12, 24, or 36 months), renewing month-to-month thereafter unless either party provides 30 days' written notice of non-renewal. Either party may terminate this Agreement upon 30 days' written notice if the other party materially breaches this Agreement and fails to cure such breach within the notice period.

Upon early termination by Customer before the end of the committed term, the unamortized build cost becomes immediately due. For the 24-month term, the unamortized balance at any given month M is: $1,875 × (24 − M) ÷ 24. For the 36-month term, the unamortized balance is: $1,875 × (36 − M) ÷ 36. These amounts are modest by design — the amortized build cost is small precisely because the infrastructure already exists.

## 8. Governing Law

This Agreement shall be governed by and construed in accordance with the laws of the State of Texas, without regard to its conflict of law provisions. Any disputes arising under this Agreement shall be resolved exclusively in the state or federal courts located in Bexar County, Texas, and each party hereby consents to the personal jurisdiction of such courts.

## 9. Entire Agreement

This Agreement, together with the Statement of Work incorporated herein, constitutes the entire agreement between the parties with respect to its subject matter and supersedes all prior and contemporaneous agreements, representations, and understandings. This Agreement may be amended only by a written instrument signed by authorized representatives of both parties.

---

**IN WITNESS WHEREOF**, the parties have executed this Agreement as of the Effective Date.

| **Hoyack LLC** | **Johnson Commercial** |
|---|---|
| Signature: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ | Signature: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ |
| Name: Brandon Cross | Name: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ |
| Title: CEO | Title: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ |
| Date: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ | Date: \_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_\_ |

---

*Questions: Brandon Cross · brandon@hoyack.com · (210) 639-8324 · https://calendly.com/hoyack*
