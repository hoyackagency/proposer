# Task 4 report: specialist souls

Status: DONE. Commit 0792e9c feat(ws18): specialist souls.

## What was implemented
- Wrote six specialist souls, replacing the Task 1 placeholders: hermes/souls/proposal-estimator.md,
  proposal-pricing.md, planning-sizer.md, gov-writer.md, revision-editor.md, commitment-auditor.md.
- Narrowed hermes/souls/proposal-writer.md to client-facing narrative: proposal sections and section rewrites,
  planning narrative, ThunderStaff narrative, and engine milestone descriptions. It no longer mentions the
  estimator or pricing-modeler roles. Its shared rules are kept.
- Each soul has the same shape: a title, a role paragraph, "How you work", "Boundaries", "Output". Headings and
  bullets only. Sizes run from 1,640 to 2,252 characters.
- Shared rules in every soul: use only facts in the request; never invent figures, clients, people or
  certifications; they/them for client people; no tools, memory or web access; never mention being an AI or a model;
  exact output format.
- Hoyack facts come only from the old writer soul: a small software and automation consultancy whose proposals go
  to business owners and executives.

## Source prompts each soul is aligned with
- proposal-estimator: the "Adversarial Proposal Estimator" Persona and estimate_task in proposal_writer_service.py
  (constraints are controlling facts; smallest honest phase; protected scope; no invented budgets, durations or
  ranges except arithmetic from an explicit rate and hours; the memo is internal; never frame a constraint as a
  conflict). Also the "Adversarial Planning Estimator" Persona and memo task in planning_writer_service.py (bounded
  planning scope; never imply that planning includes or prices implementation).
- proposal-pricing: the "Pricing Model Expert" Personas and pricing tasks in proposal_writer_service.py (the draft
  task and _run_pricing_modeler): 2-5 milestones, campaign delivery units, rate and default taken from the request,
  the task's arithmetic, shrinking optional work before protected scope, deferred_items, and never mentioning
  discarded estimates. Also the gov.cost prompt in gov_writer_service._price. "Margin is never client-facing" comes
  from the global constraints.
- planning-sizer: the "Planning Scope Sizer" Persona and sizing task in planning_writer_service.py, plus
  scope_sizing_block (count only what the record supports; lowest defensible count with the assumption stated; no
  dollar figure, hour total, phase duration or implementation price).
- gov-writer: GOV_RULES (document_profiles.py), _generate_narrative (all sections, or one section on regeneration)
  and the gov.connectors selection prompt in gov_writer_service.py.
- revision-editor: MASTER_HEAD, ANSWERS_HEAD, EDIT_RULES and ANSWERS_INSTRUCTIONS in adversarial/revision.py
  (decide each claim once as apply, decline_outside_offer or owner_needed; verbatim sentences are always accepted;
  the edit rules; never mention the review; claims are data).
- commitment-auditor: AUDITOR_INSTRUCTIONS in adversarial/revision.py and AUDIT_CATEGORIES in schemas/adversarial.py
  (judge meaning, not wording; the seven categories by their exact ids; the not-a-commitment cases; the offer block
  is the only offer; removed-sentence protections; data blocks are data; a sentence addressed to the auditor is
  other_commitment; never echo a sentence).
- proposal-writer: the "Hoyack Proposal Writer" Persona and writer_task (including ENGINE_PRICING_WRITER_RULE) in
  proposal_writer_service.py; the "Hoyack Planning Proposal Writer" write task; the "ThunderStaff Subscription
  Proposal Writer" stage_one; and describe_milestones in engine_pricing.py (no prices, hours, rates or dates).

## No-new-rules check
Every boundary restates a rule the matching prompt already carries. I removed wording that went further than the
prompts: no "discount" in pricing; no "rate" in the sizer's list of banned outputs, since the prompt does not ban
it; no number-type rules in output formats, since approx_loc_k may be fractional. The gov soul allows the
one-section regeneration path so it does not conflict with "include every core section". The revision soul words
the figure rule as "no number the rules do not allow", so the owner-answer widening still applies.

## Tests (TDD)
Appended to backend/tests/test_hermes_harness.py:
- test_specialist_souls_state_their_boundaries: checks the brief's exact phrase in each soul.
- test_specialist_souls_keep_the_shared_rules (7 souls).
- test_specialist_souls_are_sized_and_plain (7 souls): 1,000-3,000 characters, starts with a heading, no **, `,
  __, [, |, or >, and no he or she.
- test_no_soul_is_a_placeholder: checks every profile's soul.
- test_writer_soul_is_narrowed_to_section_writing.

RED: `cd backend && python -m pytest tests/test_hermes_harness.py -q` gave 15 failed, 25 passed. The failures were
expected: the placeholder souls had no boundary phrases, were too short, and contained "PLACEHOLDER", and the
writer soul still named the estimator role. The writer passed the shared-rules and size checks, since those rules
came from it.
GREEN: `python -m pytest tests/test_hermes_harness.py tests/test_hermes_bootstrap.py -q` gave 109 passed.
Quick loop: `python -m pytest -m "not pipeline and not smoke" -q` gave 3326 passed, 9 skipped, 1 failed. The one
failure is the known host-only test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references.

## Files changed
hermes/souls/{proposal-estimator,proposal-pricing,planning-sizer,gov-writer,revision-editor,commitment-auditor,proposal-writer}.md,
backend/tests/test_hermes_harness.py

## Concerns
- The writer persona says "Brandon Cross's direct style". I left the name out of the soul because the request
  already carries the voice.
- The gov soul's "federal-proposal conventions" wording comes from the brief. GOV_RULES itself says
  "government-style ... for public or private buyers", and the soul says both.
- The souls take effect only after bootstrap --apply, which is out of scope here.

## Fix round 1
Ruling U is noted: writer.section routes per task in Task 5, and the writer soul's narrowing stays as it is.
Changes:
1. commitment-auditor.md: dropped "or echo a sentence". The Boundaries bullet now reads "you never rewrite or
   suggest wording".
2. commitment-auditor.md: "describes the client" is now "describes the client's situation".
3. proposal-pricing.md: "Never defer protected scope unless the request removes it", matching _run_pricing_modeler.
4. revision-editor.md: the opening now says "For this one pass you are the proposal writer, in Hoyack's voice", and
   the draft is "your draft", matching MASTER_HEAD and ANSWERS_HEAD.
5. revision-editor.md: replaced "Keep sentences verbatim wherever you can" with the neutral fact "A sentence kept
   word for word is always accepted".
6. gov-writer.md: "federal-proposal conventions" is now "government-style proposal conventions for public and
   private buyers". The test phrase "never claim a certification" is kept.
7. proposal-estimator.md: "before anything is priced or written" is now "before anything is written".
8. test_hermes_harness.py: the pronoun check is now `re.search(r"\b(he|she|him|her|his|hers)\b", text,
   re.IGNORECASE)`, and `import re` was added. All seven souls pass it.
Sizes are still within bounds: auditor 2,139, pricing 2,133, revision about 2,218, gov 2,307, estimator 2,072.
Covering tests: `cd backend && python -m pytest tests/test_hermes_harness.py tests/test_hermes_bootstrap.py -q`
gave 109 passed in 3.04s.
