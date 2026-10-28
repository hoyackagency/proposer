# Task 4 implementation report

Status: COMPLETE. Implementation, focused TDD, required target group and self-review passed.
Base: `ef3a243dc8dbb8b48d954539ef322435e5ab408c` on `feat/rc3-layout-writer`.
Workspace: `/home/hoyack/work/proposer/.claude/worktrees/rc3`.

## Scope and implementation

Owned and changed only:

- `backend/app/services/layout/kit.py`
- `backend/app/services/export_check/checks.py`
- `backend/tests/layout/test_kit_accept.py`
- `backend/tests/test_export_check_checks.py`
- This report.

Warranty detection now excludes the bare verb “warrants”, recognizes offer forms including “We warrant” and “guaranteeing”, and handles the listed hedges. Negation scans at most 60 characters and up to three preceding tokens, refusing clause punctuation `.`, `;`, or `:` inside intervening tokens. The corrected punctuation-bounded regex is the explicit brief decision.

Kit text checks now expose `baseline_rule_hits` and remove each original section rule message only as many times as it occurs in the section. `_beyond` retains the finding and its excerpt together; `rule_hits` preserves the first surviving excerpt. Section text is cached via `BACKING_KEYS` and recursive cells. Filler headings and unmapped sections have empty baselines and remain absolute.

Commercial licensing checks all three required constraints: every phrase has a family used in backing sentences; all content-word stems occur in the section or candidate quotes; offer actors occur in a relevant commercial-family sentence. Actor comparison normalizes case, curly apostrophes, and possessive suffixes. Candidates pass their section and quotes, pull lines pass their section, and filler commercial checks stay strict. Tightened sections filter licensed commercial sentences, then run `sentence_figures` on those sentences so commercial licensing cannot bypass K2 figure checks. K3 and the auditor are unchanged.

Tightening ignores generic acronym/product-category terms and their plurals, plus weekday/month heads including hyphenated heads. Comparable source/replacement sentences (content-word Jaccard >= 0.5) must carry equal lowercase polarity marker sets. Pull lines decline section-sentence restatements at Jaccard >= 0.6 and recognize “As X put it” and “X notes” attribution patterns.

`_Figures` accepts dollar figures on money-shaped plain numbers: thousands separators, short suffixes, or USD/dollar words within three tokens before/after an occurrence. Numeric boundaries prevent a shorter number borrowing currency context from a longer integer, a thousands-formatted number, or a decimal. Sentence punctuation next to a number remains valid. Percent and cadence typing remain intact.

## Focused TDD evidence

Commands ran from `backend`, using `/home/hoyack/anaconda3/envs/proposer/bin/python` (host Python 3.13; Python 3.12 execution belongs to the final Docker gate).

1. RED: `python -m pytest tests/test_export_check_checks.py -q -k warranty`
   Output: `5 failed, 6 passed, 42 deselected in 0.43s`. All four new skip cases incorrectly reported `warranty_language`; “There is no SOW change; we guarantee uptime.” incorrectly returned no finding. These match the brief's expected failures.
2. GREEN: `python -m pytest tests/test_export_check_checks.py -q`
   Output: `53 passed in 0.88s`.
3. RED: `python -m pytest tests/layout/test_kit_accept.py -q`
   Output: collection error `ImportError: cannot import name 'CONDITION_REASON' from 'app.services.layout.kit'`; `1 error in 0.32s`.
4. First implemented kit run: `python -m pytest tests/layout/test_kit_accept.py -q`
   Output: `1 failed, 77 passed in 1.63s`. Only the repeated-dollar fixture failed because it mixed a yearly rate and a bare money amount; see controller ruling below.
5. An interim diagnostic-priority adjustment made that original fixture pass (`78 passed in 1.76s`), but was removed per controller ruling. No conditional check ordering remains.
6. Additional boundary/figure regression run: `1 failed, 84 passed in 1.75s`; the new test itself incorrectly counted four preceding currency-context tokens as three. Corrected the test to assert three preceding tokens pass and four fail.
7. Final focused kit GREEN: `python -m pytest tests/layout/test_kit_accept.py -q`
   Output: `86 passed in 1.77s`.
8. Import-cycle smoke: `python -c "import app.services.export_check.model"` exited 0 with no output.
9. Required target group (one invocation): `python -m pytest tests/layout tests/test_export_check_checks.py tests/test_export_check_model.py tests/test_adversarial.py -q`
   Output: `1070 passed in 175.64s (0:02:55)`; no skips or warnings. The K3 offer-list tests remain unchanged and pass in this group.

Additional regressions cover currency context at the three/four-token boundary, adjacent sentence punctuation, longer integer/thousands/decimal boundaries, and an otherwise licensed refunds sentence introducing an unsupported 99% figure.

## Deliberate repins and rulings

- Required design call 9 repin: the lost-name test now uses genuine product names Access and QuickBooks instead of generic ERP. Added explicit generic-term/date acceptance coverage.
- Controller ruling for `test_rule_baseline_still_declines_new_and_repeated_dollars`: both repeated amounts now include “a year”. The prescribed original fixture's first amount parsed as `3900000/year` and its second as bare `3900000`, so it introduced a new typed figure before the occurrence-baseline check. Repeating the same yearly amount isolates the intended occurrence test. Production provenance-first check ordering and cadence typing are preserved. The expected duplicate-dollar reason is unchanged.
- No other repins, no schema golden change, no stale Claude attribution/session trailers.
- F1 remains intact for Task 11: tightened and pull-line rejection paths still return `_Problem`; filler keeps its `Declined` list interface.

## Self-review and concerns

Reviewed the full scoped implementation/test diff, lazy dependency imports and cycle smoke, licence family/actor/word backing, money numeric boundaries, baseline occurrence/excerpt pairing, threshold values, and failure-order preservation. `git diff --check` passed. A scoped diff against the base confirmed the schema golden, `adversarial/revision.py`, and `test_adversarial.py` are byte-unchanged. No live systems, secrets, deployment, push, merge, subagents, or unrelated worktrees were used.

No outstanding implementation concerns. Broader integration/Python 3.12 validation remains with the final Docker gate, as assigned.

Final review: only the five owned files are included in the Task 4 commit; final `git diff --check` passed. Import consolidation and removal of one extra blank line were the only edits after the final focused kit run; they do not alter behavior.


## Review fix round 1

Fix base: `521199c4c14ce444fe154c482df9386bd4fb6609`.
Important finding: the numeric occurrence matcher could reuse the `70` prefix of `70k USD` to license `$70` when the only actual plain `70` represented hours. The complete scaled value is 70,000, so the prefix must not back an unscaled dollar amount.

Change: `_money_shaped` now excludes recognized short and word scale continuations when searching for occurrences of a plain value near currency context. This covers k/K, m/M, mm, bn/b, an optional space before a short suffix, and thousand/million/billion. Complete money-shaped matches retain their existing behavior; no provenance order or adversarial parser changes were made.

Covering test file: `backend/tests/layout/test_kit_accept.py`. Added nine distinct-value cases alongside existing decimal/thousands boundaries: `70k`, `70K`, `70M`, `70mm`, `70bn`, `70 k`, `70 thousand`, `70 million`, and `70 billion`, each in a corpus that otherwise states 70 hours.

RED command (cwd `backend`):
`/home/hoyack/anaconda3/envs/proposer/bin/python -m pytest tests/layout/test_kit_accept.py -q -k money_plain_currency_context`
Output: `9 failed, 7 passed, 79 deselected in 0.80s`. Every added scaled-value case incorrectly returned no missing dollar figure; the seven existing context/boundary cases passed.

GREEN covering command (cwd `backend`):
`/home/hoyack/anaconda3/envs/proposer/bin/python -m pytest tests/layout/test_kit_accept.py -q`
Output: `95 passed in 1.87s`.

Self-review checked the continuation alternatives against recognized numeric multiplier forms, preservation of complete-value and three-token behavior, and the scoped diff. `git diff --check` passed. Export checks were unaffected and were not repeated; the broader required group remains the original 1,070-pass result, with final integration/Python 3.12 assigned to the Docker gate. No remaining concern from this finding.
