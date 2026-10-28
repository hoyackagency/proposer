# Task 5 implementation report — accurate layout reporting

Status: implementation complete, ready for independent review.

Worktree: `/home/hoyack/work/proposer/.claude/worktrees/rc3`
Branch: `feat/rc3-layout-writer`
BASE: `0e88c03437158274d217e72100abb0abbdf80353`
Implementation commit: `175ee85` (`fix(layout): report repairs against the kept render`).

## Scope and implementation

Read the exact Task 5 brief first, then dispatch-common.md, global-context.md and progress.md. Preserved the authoritative appended F6 correction. No brief or whole plan was regenerated; no agents, live services, secret files, deployments, merges or pushes were used. Only the seven owned implementation/test files and this report changed.

- `backend/app/services/layout/repair.py`: adds the `Repair.target` and `Repair.height` interfaces, `_Best.render`, and `LayoutResult.final_measure`. Chart heights come from the same measured title-aware height/window calculation, with the registry footprint fraction fallback. Move-up details name the receiving section, while the repair is reported under the moved section. Filler wording includes heading, proposed label and text; figure wording/rows are appended only when the figure prints.
- The loop stamps declines with their first planning render, deduplicates `(item, reason)` with `setdefault`, tracks planned renders and per-repair planning metadata, and carries the last meaningful hole-level decline into LEFT by section. Planner-returned declines remain unchanged. Kept repairs are renumbered to their target section in the kept measure, with planning page/render retained; missing targets retain their planning page plus an explicit planned-render suffix. Consecutive glance fits collapse to the latest level.
- LEFT preserves existing glance/reverted/cap precedence, adds the move-up prefix and unplanned-render/placed-content reasons, carries chart budget and charts-off reasons, and reports non-hole front matter, contract, sectionless body and non-last section pages with scope. The document's last reported page reason carries the last-page suffix. The cover remains excluded.
- F6: the residual-hole figure reason searches the kept, renumbered placements in reverse order and considers `chart`, `labelled_figure` and `resize` with known heights. A later kept resize therefore supersedes the original placement height without mutating that original immutable `Repair`. The new four-case regression exercises chart/labelled placements both before and after a kept resize. Tasks 6 and 7 must set `Repair.height` as declared in their interfaces; production labelled/resize planner generation remains in those tasks.
- `backend/app/services/document_service.py`: a final TOC digit mismatch sets `repaginated` and the note before either the remaining-cap extra render or the cap-spent log path. The loop compares actual final/kept `page_count` directly, avoiding double-subtraction of dropped sentinel pages.
- `frontend/src/ExportCheck.tsx`: keeps the aggregate count, displays the optional orange note, and groups nonempty LEFT scopes as Body, Front matter and Contract. Old reports with missing `scope` default to Body.
- Tests: `backend/tests/layout/test_layout_loop.py`, `test_repair_kit.py`, `test_layout_pass_with_kit.py`, and `test_repair_rung1.py` cover kept-page truth, moved/filler targets, wording, chart height, section-keyed declines and budget reasons, scope rows, final measurement and TOC repagination, and F6.

## Rulings and deliberate re-pins

All re-pins are explained in implementation commit `175ee85`.

1. `test_glance_fit_escalates_levels_until_one_page`: two planning-page-4 rows become one highest-level row on kept page 3, retaining planning page 4/render 2.
2. `test_glance_fit_skips_level_one_through_the_loop`: level 2 + level 3 rows become the final level 3 row.
3. `test_report_names_why_each_page_was_left` and `test_left_reason_with_a_kit_follows_the_precedence`: follower verdicts gain `move up: `; continuation verdicts stay unchanged. The direct `declined=` legacy path remains covered.
4. `test_move_up_packs_next_section_when_measured_height_fits`: the detail names `moves up under Issues You Face` instead of stale planning page 5; its repair/type assertions remain.
5. Additional real-Chromium assertion discovered by focused run: `test_export_without_kit_reports_absent` previously required kit-not-ready/glance on every LEFT row. It now validates the expected reasons for new front-matter/contract/body reporting rows while preserving fill, reason, actual page count, sentinel removal and PDF cleanup checks.
6. Additional real-Chromium assertion discovered by focused run: `test_export_fits_a_spilled_glance_on_a_real_render` expected levels 2 and 3. It now expects collapsed final level 3 while preserving actual PDF one-page glance, next-page Overview and TOC checks.

The controller explicitly accepted rulings 5 and 6 during implementation as consequences of truthful final-kept reporting. No blocking interface conflict arose. Where a measure has no sectioned pages at all, a sectionless page after the cover is reported as unrepairable body: there is no positional evidence to label it front matter or contract.

## TDD and verification evidence

All pytest commands ran under `/home/hoyack/anaconda3/envs/proposer/bin/python` from `backend`. The host interpreter is Python 3.13; production code uses Python 3.12-compatible constructs. Python 3.12 and whole-branch integration remain assigned to the controller's final gate, so no redundant broad backend suite was run.

### RED — regression tests before implementation

Command:
```sh
cd backend
/home/hoyack/anaconda3/envs/proposer/bin/python -m pytest tests/layout/test_layout_loop.py tests/layout/test_repair_kit.py tests/layout/test_layout_pass_with_kit.py tests/layout/test_repair_rung1.py -q
```

Output (`/tmp/task5-red.log`):
```text

==================================== ERRORS ====================================
______________ ERROR collecting tests/layout/test_layout_loop.py _______________
ImportError while importing test module '/home/hoyack/work/proposer/.claude/worktrees/rc3/backend/tests/layout/test_layout_loop.py'.
Hint: make sure your test modules/packages have valid Python names.
Traceback:
/home/hoyack/anaconda3/envs/proposer/lib/python3.13/importlib/__init__.py:88: in import_module
    return _bootstrap._gcd_import(name[level:], package, level)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
tests/layout/test_layout_loop.py:21: in <module>
    from app.services.layout.repair import (CHART_SMALL, LAST_PAGE_SUFFIX, LEFT_CONTRACT, LEFT_FRONT, LEFT_NOT_LAST, LEFT_SECTIONLESS, LEFT_SMALL,
E   ImportError: cannot import name 'CHART_SMALL' from 'app.services.layout.repair' (/home/hoyack/work/proposer/.claude/worktrees/rc3/backend/app/services/layout/repair.py)
__________ ERROR collecting tests/layout/test_layout_pass_with_kit.py __________
ImportError while importing test module '/home/hoyack/work/proposer/.claude/worktrees/rc3/backend/tests/layout/test_layout_pass_with_kit.py'.
Hint: make sure your test modules/packages have valid Python names.
Traceback:
/home/hoyack/anaconda3/envs/proposer/lib/python3.13/importlib/__init__.py:88: in import_module
    return _bootstrap._gcd_import(name[level:], package, level)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
tests/layout/test_layout_pass_with_kit.py:16: in <module>
    from app.services.layout.repair import CHART_SMALL, CHARTS_OFF, NO_FIT, TEXT_RULE, run_layout_pass
E   ImportError: cannot import name 'CHART_SMALL' from 'app.services.layout.repair' (/home/hoyack/work/proposer/.claude/worktrees/rc3/backend/app/services/layout/repair.py)
=========================== short test summary info ============================
ERROR tests/layout/test_layout_loop.py
ERROR tests/layout/test_layout_pass_with_kit.py
!!!!!!!!!!!!!!!!!!! Interrupted: 2 errors during collection !!!!!!!!!!!!!!!!!!!!
2 errors in 0.67s
```

### Intermediate focused run — exposes the two additional real-render re-pins

Same focused command after implementation. Output (`/tmp/task5-focused.log`):
```text
...........F..F...........................................               [100%]
=================================== FAILURES ===================================
____________________ test_export_without_kit_reports_absent ____________________

standard_bound = (<sqlmodel.orm.session.Session object at 0x7f1c91cd0c30>, Proposal(campaign_ids_json='[]', hide_scope_limitations=Fals...son='{}', proposal_template='default'), PosixPath('/tmp/pytest-of-hoyack/pytest-2099/test_export_without_kit_report0'))
fake_render = None
monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at 0x7f1c91e6b860>
request = <FixtureRequest for <Function test_export_without_kit_reports_absent>>

    @needs_chromium
    def test_export_without_kit_reports_absent(standard_bound, fake_render, monkeypatch, request) -> None:
        """Review Focus 5: no kit at all — the cover-only document renders with the break rules, rung 1 and the glance fit,
        and the report says kit_state absent with every page's fill and every left page's reason."""
        s, p, _ = standard_bound
        directory = Path(tempfile.mkdtemp(prefix="layout-pdf-", dir=Path(__file__).resolve().parent))  # snap Chromium cannot read /tmp
        request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
        monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
        renders: list[Path] = []
        real = docs._render_html_to_pdf
        monkeypatch.setattr(docs, "_render_html_to_pdf", lambda html_path, pdf_path: renders.append(pdf_path) or real(html_path, pdf_path))
        record = docs.generate_pdf(s, p.id, force=True, persist=False)
        layout = json.loads(record.check_report_json)["layout"]
        pages = docs._pdf_page_text(directory / record.storage_key)
        assert layout["kit_state"] == "absent" and 2 <= layout["renders"] == len(renders) <= LIMITS.max_renders
        assert [page["page"] for page in layout["pages"]] == list(range(1, len(pages) + 1))
        assert all(0.0 <= page["fill"] <= 1.0 for page in layout["pages"])
        assert layout["pages"][0]["sections"] == [] and layout["pages"][1]["sections"] == []  # the cover, the TOC page
        assert any(GLANCE_HEADING in page["sections"] for page in layout["pages"]) and any("Pricing" in page["sections"] for page in layout["pages"])
        assert layout["kinds_used"] == ["investment", "phases", "hours"]  # document order
        for left in layout["left"]:
            assert left["fill"] <= 0.75 and left["reason"]
>           assert "layout kit not ready" in left["reason"] or "glance" in left["reason"]
E           AssertionError: assert ('layout kit not ready' in 'front matter (contents, version history): reported, not repaired' or 'glance' in 'front matter (contents, version history): reported, not repaired')

tests/layout/test_layout_loop.py:353: AssertionError
______________ test_export_fits_a_spilled_glance_on_a_real_render ______________

standard_bound = (<sqlmodel.orm.session.Session object at 0x7f1c91ec6650>, Proposal(campaign_ids_json='[]', hide_scope_limitations=Fals...son='{}', proposal_template='default'), PosixPath('/tmp/pytest-of-hoyack/pytest-2099/test_export_fits_a_spilled_gla0'))
monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at 0x7f1c9199b120>
request = <FixtureRequest for <Function test_export_fits_a_spilled_glance_on_a_real_render>>

    @needs_chromium
    def test_export_fits_a_spilled_glance_on_a_real_render(standard_bound, monkeypatch, request) -> None:
        """The glance, with its chart drawn at the old 300 px, spills onto a second page. The export takes the glance fit on a real
        render: level 2 first (a spill reads as a spill once the front matter is measured with the rest, and one Out of scope
        bullet leaves level 1 nothing to gain), then level 3, the lower chart cap. The glance ships on one page, Overview starts
        the next, and the table of contents says so."""
        s, p, _ = standard_bound
        monkeypatch.setattr(docs.design_tokens, "GLANCE_CHART_HEIGHT_PX", 300)
        monkeypatch.setattr(charts.render, "_default_dir", lambda: Path.home() / ".cache" / "proposer-chart-tests" / "layout-loop")  # snap Chromium
        directory = Path(tempfile.mkdtemp(prefix="layout-pdf-", dir=Path(__file__).resolve().parent))
        request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
        monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
        record = docs.generate_pdf(s, p.id, force=True, persist=False)
        layout = json.loads(record.check_report_json)["layout"]
        pdf = directory / record.storage_key
        pages = docs._pdf_page_text(pdf)
>       assert [(r["rung"], r["detail"]) for r in layout["repairs"] if r["rung"] == "glance_fit"] == [
            ("glance_fit", "level 2: compact spacing"), ("glance_fit", "level 3: lower chart cap")]
E       AssertionError: assert [('glance_fit...r chart cap')] == [('glance_fit...r chart cap')]
E
E         At index 0 diff: ('glance_fit', 'level 3: lower chart cap') != ('glance_fit', 'level 2: compact spacing')
E         Right contains one more item: ('glance_fit', 'level 3: lower chart cap')
E         Use -v to get more diff

tests/layout/test_layout_loop.py:397: AssertionError
=========================== short test summary info ============================
FAILED tests/layout/test_layout_loop.py::test_export_without_kit_reports_absent
FAILED tests/layout/test_layout_loop.py::test_export_fits_a_spilled_glance_on_a_real_render
2 failed, 56 passed in 8.89s
```

### GREEN — focused group

Same focused command after the justified re-pins. Output (`/tmp/task5-focused-green.log`):
```text
..........................................................               [100%]
58 passed in 9.21s
```

### GREEN — required complete layout group (run once)

Expanded the F6 test from two cases (kept resize of chart/labelled) to four cases (also direct chart/labelled placements) before this required group. This is why the complete suite has two additional cases beyond the earlier focused run.

Command:
```sh
cd backend
/home/hoyack/anaconda3/envs/proposer/bin/python -m pytest tests/layout -q
```

Output (`/tmp/task5-layout-green.log`):
```text
........................................................................ [ 27%]
........................................................................ [ 54%]
........................................................................ [ 81%]
..................................................                       [100%]
266 passed in 28.38s
```

### GREEN — frontend production build

Command:
```sh
cd frontend
npm run build
```

Output (`/tmp/task5-frontend-build.log`):
```text

> hoyack-proposer-frontend@0.1.0 build
> tsc -b && vite build

vite v5.4.21 building for production...
transforming...
✓ 2628 modules transformed.
rendering chunks...
computing gzip size...
dist/index.html                   0.40 kB │ gzip:   0.27 kB
dist/assets/index-Ct9XHM_R.css    3.82 kB │ gzip:   1.18 kB
dist/assets/index-CISpS3SO.js   697.51 kB │ gzip: 218.05 kB

(!) Some chunks are larger than 500 kB after minification. Consider:
- Using dynamic import() to code-split the application
- Use build.rollupOptions.output.manualChunks to improve chunking: https://rollupjs.org/configuration-options/#output-manualchunks
- Adjust chunk size limit for this warning via build.chunkSizeWarningLimit.
✓ built in 2.67s
```

### Self-review and repository checks

- Reviewed the complete seven-file diff against the brief and F6, including target/page selection, kept-only placements, first-decline stamping, section-based decline suppression after a kept repair, planner decline compatibility, scope ordering, cap behavior and TOC paths.
- `git diff --check`: passed, no output.
- `git diff --name-only 0e88c03437158274d217e72100abb0abbdf80353 -- backend/tests/golden/hoyack_draft_schema.json`: no output; the schema golden is unchanged.
- No unrelated owned-interface changes or unresolved implementation concerns found. No obsolete Claude attribution/session trailer added.

## Remaining concerns / handoff

- Existing Vite minified chunk-size warning persists; it is unrelated to these report UI changes.
- Actual Task 6 labelled generation and Task 7 redraw/resize integration are pending those tasks. The report-side F6 path is covered using deterministic scripted planner repairs and requires their declared `height` values. The later whole-branch gate should exercise the integrated path.
- Final Python 3.12 / whole-branch integration verification belongs to the controller's final gate.
