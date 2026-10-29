"""A7: planning-page declines must never impersonate pages of the kept PDF."""
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.layout import repair
from app.services.layout.holes import find_holes
from app.services.layout.kit import LayoutKit, PullLine
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.report import Declined
from tests.layout.test_holes import GLANCE, ISSUES, OVERVIEW, PRICING, _measure
from tests.layout.test_repair_rung1 import EXEC, _y


def run(measures, kit=None):
    calls = []
    def render(overrides):
        calls.append(overrides)
        return Path('/offline-scripted.pdf'), measures[min(len(calls)-1, len(measures)-1)]
    result = repair.run_layout_pass(render, kit=kit or LayoutKit(draft_hash='x'), kit_state='ready',
        draft_raw={}, section_texts={}, include_charts=True, page_count_hint=0, seed=0)
    return result, calls


def test_move_decline_remaps_away_from_final_contract_page():
    """Larkfield: the moved section's old page is now contract; report its kept page instead."""
    first = _measure([(.95,(GLANCE,)),(.95,(OVERVIEW,)),(.40,(PRICING,)),(.30,(EXEC,)),(.90,())],
        {GLANCE:(3,_y(.95)),OVERVIEW:(4,_y(.95)),PRICING:(5,_y(.40)),EXEC:(6,_y(.30))}, first_page=3)
    kept = _measure([(.95,(GLANCE,)),(.95,(OVERVIEW,)),(.90,(PRICING,EXEC)),(.90,())],
        {GLANCE:(3,_y(.95)),OVERVIEW:(4,_y(.95)),PRICING:(5,_y(.40)),EXEC:(5,_y(.90))}, first_page=3)
    result,_ = run([first,kept])
    moved = next(d for d in result.report.declined if d.reason == repair.MOVES_UP)
    assert moved.item == f'page 5 ({EXEC})'
    assert (moved.planned_page,moved.render) == (6,1)
    assert result.report.pages[-1].sections == []
    assert [(r.rung,r.page) for r in result.report.repairs] == [('move_up',5)]


def test_decline_remaps_away_from_new_front_matter_page():
    first = _measure([(.50,()),(.70,(ISSUES,))],{ISSUES:(4,_y(.70))},first_page=3)
    kept = _measure([(.50,()),(.50,()),(.90,(ISSUES,))],{ISSUES:(5,_y(.90))},first_page=3)
    kit = LayoutKit(draft_hash='x',pull_lines=[PullLine(section=ISSUES,text='Slow is smooth and smooth is fast.')])
    result,_ = run([first,kept],kit)
    pages = [d for d in result.report.declined if d.item.startswith('page ')]
    assert pages and all(d.item == f'page 5 ({ISSUES})' for d in pages)
    assert all((d.planned_page,d.render) == (4,1) for d in pages)
    assert [(r.rung,r.page) for r in result.report.repairs] == [('pull_line',5)]


def test_valid_unchanged_decline_keeps_page_and_adds_provenance():
    measure = _measure([(.70,(ISSUES,))],{ISSUES:(4,_y(.70))},first_page=4)
    result,_ = run([measure])
    assert result.report.declined
    assert all(d.item == f'page 4 ({ISSUES})' and d.planned_page == 4 and d.render == 1
               for d in result.report.declined)
    assert result.report.repairs == []


@pytest.mark.parametrize('shift',[False,True])
def test_discarded_plan_declines_remain_distinct_with_original_provenance(monkeypatch,shift):
    first = _measure([(.50,(ISSUES,)),(.90,())],{ISSUES:(4,_y(.50))},first_page=4)
    number = 5 if shift else 4
    worse = _measure([(.30,(ISSUES,)),(.90,())],{ISSUES:(number,_y(.30))},first_page=number)
    count = 0
    def plan(measure,kit,*,overrides,**kwargs):
        nonlocal count
        count += 1
        hole = find_holes(measure)[0]
        declines = [Declined(item=f'page {hole.page} ({ISSUES})',reason=repair.NO_FIT,excerpt='original evidence')]
        repairs = [repair.Repair(hole,'tightened','attempted shorter text',None,None)] if count == 1 else []
        return replace(overrides,compact_headings={ISSUES}),repairs,declines
    monkeypatch.setattr(repair,'plan_repairs',plan)
    result,calls = run([first,worse,first])
    assert result.measure is first and result.report.repairs == []
    assert calls[-1] == LayoutOverrides(sentinels=False)
    assert [(d.item,d.planned_page,d.render,d.reason,d.excerpt) for d in result.report.declined] == [
        (f'page 4 ({ISSUES})',4,1,repair.NO_FIT,'original evidence'),
        (f'page 4 ({ISSUES})',number,2,repair.NO_FIT,'original evidence')]


def test_removed_section_falls_back_to_history_without_dropping_attempt(monkeypatch):
    first = _measure([(.50,(ISSUES,)),(.95,(OVERVIEW,))],
        {ISSUES:(4,_y(.50)),OVERVIEW:(5,_y(.95))},first_page=4)
    kept = _measure([(.95,(OVERVIEW,)),(.90,())],{OVERVIEW:(4,_y(.95))},first_page=4)
    candidate = Declined(item='candidate current_future (Issues You Face)',reason='source guard',excerpt='kept quote')
    def plan(measure,kit,*,overrides,**kwargs):
        hole = find_holes(measure)[0]
        return overrides,[repair.Repair(hole,'tightened','attempt',None,None)],[
            Declined(item=f'page 4 ({ISSUES})',reason=repair.NO_FIT),candidate]
    monkeypatch.setattr(repair,'plan_repairs',plan)
    result,_ = run([first,kept])
    history, nonpage = result.report.declined
    assert history.item == f'section {ISSUES} (planning history)'
    assert (history.planned_page,history.render,history.reason) == (4,1,repair.NO_FIT)
    assert nonpage.item == candidate.item and nonpage.excerpt == 'kept quote'
    assert nonpage.planned_page is None and nonpage.render == 1


@pytest.mark.parametrize('other_section',[False,True])
def test_continuation_offset_is_preserved_without_guessing_another_sections_page(monkeypatch,other_section):
    # A genuine continuation hole one page before the section end.
    first = _measure([(.95,(PRICING,)),(.50,(PRICING,)),(.95,(PRICING,))],{PRICING:(6,_y(.95))},first_page=4)
    kept = _measure([(.95,(OVERVIEW if other_section else PRICING,)),(.95,(PRICING,)),(.90,())],
        {OVERVIEW:(4,_y(.95)),PRICING:(5,_y(.95))},first_page=4)
    def plan(measure,kit,*,overrides,**kwargs):
        hole = find_holes(measure)[0]
        return overrides,[repair.Repair(hole,'tightened','attempt',None,None)],[
            Declined(item=f'page 5 ({PRICING})',reason=repair.NO_FIT)]
    monkeypatch.setattr(repair,'plan_repairs',plan)
    result,_ = run([first,kept])
    (decline,) = result.report.declined
    assert decline.item == (f'section {PRICING} (planning history)' if other_section else f'page 4 ({PRICING})')
    assert (decline.planned_page,decline.render) == (5,1)
