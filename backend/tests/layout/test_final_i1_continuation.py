"""Scoped rereview residuals: embedded refund actors and reachable old stored pulls."""
import json

import pytest

from app.models import AgentRun
from app.services.layout import editor, repair
from app.services.layout.kit import ChartCandidate, LayoutKit, PullLine, draft_hash
from app.services.layout.registry import REGISTRY
from tests.layout.test_kit_accept import DRAFT_RAW, EXEC, KEEP_ALIVE, accept_on, kit
from tests.layout.test_repair_kit import SOL, TEXTS, plan, spill
from tests.test_exhibits_writer import seed


@pytest.mark.parametrize('obligation', [
    'We require the client to refund deposits.',
    'We ask you to refund deposits.',
])
@pytest.mark.parametrize('faithful', [False, True])
def test_embedded_refund_actor_survives_acceptance_and_placement(obligation, faithful):
    source = obligation + ' We review delivery at kickoff for the pilot.'
    claim = obligation if faithful else 'We refund deposits'
    candidate = ChartCandidate(section=EXEC, kind='commitments', source_quotes=[source], rows=[
        dict(what=claim, by_when='at kickoff', milestone='pilot'),
        dict(what='We review delivery', by_when='at kickoff', milestone='pilot'),
    ])
    accepted, declined = accept_on({**DRAFT_RAW, 'executive_summary': source},
                                  kit(candidates=[candidate], pull_lines=[KEEP_ALIVE]))
    assert bool(accepted.candidates) is faithful, declined
    assert bool(repair._guard_figure_text(candidate, REGISTRY['commitments'], None, EXEC, source)) is not faithful


@pytest.mark.parametrize('text,allowed', [('We refund deposits.', False), ('We do not refund deposits.', True)])
def test_old_stored_pull_is_guarded_before_placement(db_session, text, allowed):
    source = ('We do not refund deposits after the initial discovery review because those funds cover '
              'approved work already delivered.')
    raw = {**DRAFT_RAW, 'solutions_that_define_success': source}
    proposal = seed(db_session)
    stored = LayoutKit(draft_hash=draft_hash(raw), pull_lines=[PullLine(section=SOL, text=text)])
    # This is the persisted payload shape accepted at FIX_BASE; load through the real ready-kit resolver.
    db_session.add(AgentRun(proposal_id=proposal.id, agent_name='layout_editor', status='completed',
                           input_json='{}', output_json=json.dumps({'draft_hash': draft_hash(raw), 'kit': stored.model_dump(), 'declined': []})))
    db_session.commit()
    loaded, state = editor.latest_kit(db_session, proposal.id, raw)
    assert state == 'ready' and loaded.pull_lines[0].text == text
    overrides, repairs, declined = plan(spill(7.5), loaded, texts={**TEXTS, SOL: source})
    assert bool(overrides.inserts) is allowed, (repairs, declined)
    assert [item.wording for item in repairs if item.rung == 'pull_line'] == ([text] if allowed else [])
    if not allowed:
        assert any(item.item == f'pull line {SOL}' and 'commercial phrase' in item.reason for item in declined)
