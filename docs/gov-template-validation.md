# Gov template — implementation and Acme validation

Date: 2026-10-11

**Note, 2026-12-05.** The Thunderstaff subscription variant is retired. What this document says about it describes removed behaviour; stored Thunderstaff drafts still load, export and revise.

**Note, 2026-11-11.** This is the validation record of that date, and its results table is unchanged. Three things in it are no longer how the application works: live generation now goes through the Hermes `gov-writer` profile (there is no direct OpenAI call), Alembic owns the Postgres schema (the "Migrations" row describes the earlier idempotent startup step), and the backend suite has grown from 288 to 6,301 tests, run by `scripts/check.sh`. Since Phase A (2026-10-24) Gov sections are written in parallel, and a draft with `[Input needed: ...]` placeholders exports only when forced. The "Reproduce" commands below still work; the local review copies linked there are git-ignored generated files and exist only after a run. See [the specification's change list](gov-proposal-template-spec.md) and `README.md`.

## Implemented

Gov is a proposal-level document profile, independent of campaigns, LLM provider profiles, and pricing methods. It is available when creating a proposal and in Proposal Settings on an existing proposal. Optional bid details support requirements, evaluation instructions, supplied experience, administrative information, and buyer line-item labels.

Gov drafts have versioned structured sections, editable tables, source references, calculated pricing, and linked review items. Saving edits creates another run. Targeted regeneration preserves the other sections and the price snapshot; regenerating pricing triggers a consistency review. Previous versions are accessible in the workspace's read-only Draft history view. Saved document profiles control exports even after the proposal's selection changes.

Markdown, HTML preview, DOCX, and PDF use the same ordered content. Gov omits the MSA unless explicitly selected, keeps missing evidence visible, and does not export a commercial placeholder when generation fails. Generated filenames are unique, preserving previous downloadable files. Default proposal prompts and draft schemas remain unchanged.

## Synthetic scenario

The committed [Acme RFP fixture](../backend/tests/fixtures/acme-rfp.md) is explicitly fictional. Acme is a private manufacturer supplying government contractors. The requested pilot reads purchase-order PDFs from a shared mailbox, extracts fields for review, requires human approval, records an audit trail, and includes handover/training. Five source-numbered requirements and a buyer-defined test set exercise traceability and acceptance criteria. The fixture intentionally requests separate volumes, a page limit, and a signed declaration so the application must flag manual submission tailoring.

The supplied fictional offeror reference is attributed as fictional private-sector experience. No federal identifiers, security clearances, reference contacts, or numerical performance results are supplied. Test pricing is 120 hours at $150/hour, totaling $18,000.

## Verification results

| Check | Result |
|---|---|
| Backend regression and Gov acceptance suite | 288 tests passed, including legacy Hoyack golden prompt/schema tests, planning, Thunderstaff, Gov lifecycle, and actual Chromium PDF pagination. |
| MCP tests | 4 passed, including Gov creation/settings, draft edits, and section-regeneration passthrough. |
| Frontend | TypeScript and Vite production build passed. Existing bundle-size advisory remains. |
| Live model generation | OpenAI `gpt-5.4-mini` generated an Acme RFP response and a private-bid sample without structured federal/bid metadata. A live executive-summary regeneration also completed. |
| Edit preservation | An operator edit in Technical Approach survived executive-summary regeneration; the calculated price snapshot stayed unchanged. |
| Export checks | Both live samples produced Markdown, HTML, DOCX, and PDF. Final PDFs contain 12 pages each, preserve $18,000, show Draft, and include the Gov headings. |
| Visual checks | Reviewed cover, contents, requirements table, pricing/qualifications, and workspace at desktop and mobile sizes. Corrected PDF TOC matches that initially confused matrix cross-references with actual headings; added a regression test. |
| DOCX pagination | Converted the RFP DOCX with LibreOffice; page-reference fields resolved to the document's own pagination (10 pages in that renderer). DOCX layout can differ from browser PDF layout. |
| Browser workflow | Created Gov via the UI; edited, saved and reloaded a draft; opened a prior version in Draft history; switched to Default while retaining the saved Gov draft; no browser page errors. |
| Migrations | Repeated the migration twice on existing SQLite and PostgreSQL 16 tables; old rows retained Default and empty optional context. |
| Isolation | Tests used separate in-memory/temporary SQLite databases and a temporary PostgreSQL container. The existing Proposer application's database was not used for synthetic records. |

The live drafts intentionally retain review items for missing committed personnel, evidence, and submission-specific requirements. A generated draft does not satisfy Acme's separate-volume or signed-form request by itself. The 12-page combined PDF does not assert compliance with the buyer's 10-page technical-volume limit.

## Reproduce

From `backend`, with development dependencies and Chromium installed:

```bash
python -m pytest -q
python scripts/validate_gov_acme.py
# --live makes real model calls through a Hermes profile (blank --profile uses HERMES_PROFILE, default proposal-writer):
python scripts/validate_gov_acme.py --live --profile proposal-writer
```

The default validation script uses a controlled narrative fixture. `--live` makes actual model calls. Both write artifacts to `backend/generated_documents/gov-acme/` and emit `validation-report.json`; the latter identifies the mode and source model. The script creates its own in-memory database.

The optional Playwright browser check is `backend/scripts/validate_gov_browser.py`. It refuses databases other than `sqlite:////tmp/gov-validation.db`; run it against the isolated backend and a frontend specified by `GOV_UI_URL`. It uses a saved live Acme artifact as the starting draft and changes only synthetic test records.

Local review copies are [Acme RFP proposal (PDF)](../backend/generated_documents/gov-acme/acme-rfp-proposal.pdf), [DOCX](../backend/generated_documents/gov-acme/acme-rfp-proposal.docx), and [private-bid sample (PDF)](../backend/generated_documents/gov-acme/acme-private-proposal.pdf). Generated artifacts are intentionally Git-ignored; the RFP fixture, validation scripts, and tests are committed so they can be reproduced.

## Boundaries

- V1 exports a combined draft. Independent volumes, buyer forms, signatures, special layouts, and submission are manual follow-up work, as specified.
- DOCX contents use Word page-reference fields with update-on-open. If a document viewer does not update fields automatically, refresh them in Word or LibreOffice before distributing the DOCX.
- Supplied price-item labels map one-to-one onto calculated rows; a row-count mismatch produces a clear error instead of guessing a CLIN allocation. Unsupported pricing methods require an existing calculated pricing record.
- Automated checks find structural gaps, absent evidence, unsupported blanket claims, and monetary figures outside pricing. They do not independently verify credentials or prove every narrative assertion. Operator review remains part of the proposal workflow.
- Structured administrative details, attachments, and past-performance evidence are manually editable; their regeneration controls are omitted to keep those facts under operator control.
- No production deployment or proposal submission is part of this change.
