from types import SimpleNamespace

from app.services.charts.advisory import specs
from tests.test_engagement_binding import standard_bound, fake_render  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401


def draft(fee='$15,000', scope='Block 1 of the advisory engagement'):
    return SimpleNamespace(pricing=f'''| Term | Arrangement |
| --- | --- |
| Proposal scope | {scope} |
| Hourly rate | $150 per hour |
| Hours per block | 100 hours across calls, reviews, and general advisory support |
| Block 1 fee | {fee} |''')


def test_confirmed_block_charts_use_offer_arithmetic_without_calendar_or_allocations():
    charts = specs(draft())
    assert len(charts) == 2
    assert charts[0]['bars'] == [{'label': 'Block 1 advisory allowance', 'hours': 100, 'hours_label': '100'}]
    assert charts[1]['points'][-1] == {'hours': 100, 'value': 15000}
    assert all(p['value'] == p['hours'] * 150 for p in charts[1]['points'])
    assert 'not an invoice or payment schedule' in charts[1]['caption']
    assert not any(k in c for c in charts for k in ('weeks', 'start', 'date', 'phases'))


def test_inconsistent_fee_is_not_charted():
    assert specs(draft(fee='$16,000')) == []


def test_other_project_offers_are_unchanged():
    assert specs(draft(scope='Application delivery')) is None


def test_malformed_and_zero_values_are_not_charted():
    assert specs(draft(fee='$1.2.3')) == []
    assert specs(draft(fee='$0')) == []


def test_block_binding_bypasses_internal_delivery_estimates(standard_bound, fake_render):
    from app.services import document_service, engagement_binding

    session, proposal, _ = standard_bound
    original = document_service.latest_proposal_draft(session, proposal.id)
    block = original.model_copy(update={'pricing': draft().pricing})
    bound = engagement_binding.bind(session, proposal, block, charts=True)
    assert set(bound.engine_charts['images']) == {'hours', 'block_value'}
    assert '<!-- chart:block_value -->' in bound.pricing
    assert bound.engagement is None
    assert bound.pricing_model.total_hours == original.pricing_model.total_hours


def test_block_chart_switch_is_respected(standard_bound, fake_render):
    from app.services import document_service, engagement_binding

    session, proposal, _ = standard_bound
    proposal.include_charts = False
    original = document_service.latest_proposal_draft(session, proposal.id)
    block = original.model_copy(update={'pricing': draft().pricing})
    bound = engagement_binding.bind(session, proposal, block, charts=True)
    assert bound.engine_charts is None
    assert bound.engagement is None


def test_block_graphs_preserve_approved_prose(standard_bound, monkeypatch):
    from app.services import document_service
    from app.services.layout.kit import LayoutKit, PullLine

    session, proposal, _ = standard_bound
    original = document_service.latest_proposal_draft(session, proposal.id)
    block = original.model_copy(update={'pricing': draft().pricing})
    kit = LayoutKit(draft_hash='example', pull_lines=[PullLine(section='Executive Summary', text='Extra wording')])
    monkeypatch.setattr(document_service.editor, 'latest_kit', lambda *args: (kit, None))
    filtered, _ = document_service._layout_kit(session, proposal.id, block.model_dump())
    assert filtered.pull_lines == []
    assert kit.pull_lines  # Stored kit and other proposals remain unchanged.
