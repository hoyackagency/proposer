"""The weekly pace, the maximum pace, the short-bid cutoff and the quote defaults come from the organization's commercial
settings (Settings, Proposals, Commercial), not from the writer's agent config or a literal (Unified Settings step 5)."""

from datetime import date

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal
from app.schemas.proposal_writer import ProposalWriterRequest
from app.schemas.quote import QuoteTerms
from app.services import quote
from app.services.defaults_snapshot import stamp_new_proposal
from app.services.settings_store import get_org_settings
from tests.settings_fixtures import HOYACK_SETTINGS, with_commercial
from tests.test_pace_and_dates import APR1, JAN5, m380

LATE_22 = ProposalWriterRequest(start_date=JAN5, target_date=APR1, target_milestone="3")  # needs 23 h/week to meet Apr 1


def dated(commercial):
    """tests/test_pace_and_dates.py's late milestone 3 of 22, with its faster option bounded by `commercial`."""
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=commercial.weekly_pace_hours)
    return pws._apply_calendar(model, LATE_22, today=date(2026, 10, 27), max_pace=commercial.max_pace_hours)


def test_pace_and_cutoff_come_from_settings(db_session) -> None:
    c = with_commercial(db_session, weekly_pace_hours=12, max_pace_hours=30, short_bid_budget_max=5000)
    assert pws.opening_pace(ProposalWriterRequest(), m380(), c) == 12.0
    assert pws.short_bid_mode(ProposalWriterRequest(target_budget=6000), discovery="", constraints="", commercial=c) is False
    assert pws.short_bid_mode(ProposalWriterRequest(target_budget=5000), discovery="", constraints="", commercial=c) is True
    option = dated(c).faster_option
    assert option.weekly_hours is not None and option.weekly_hours <= 30


def test_the_maximum_pace_bounds_the_faster_option(db_session) -> None:
    assert dated(HOYACK_SETTINGS.commercial).faster_option.weekly_hours == 23  # today: the bound is 40
    capped = dated(with_commercial(db_session, max_pace_hours=22))
    assert capped.faster_option.weekly_hours is None and capped.faster_option.meets == APR1  # no pace up to 22 meets it


def test_writer_config_value_no_longer_moves_the_pace(db_session, monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _s, _k, _organization=None: {"default_weekly_hours": 99,
                                                                                             "short_bid_budget_max": 1})
    stored = get_org_settings(db_session, None).commercial
    assert pws.opening_pace(ProposalWriterRequest(), m380(), HOYACK_SETTINGS.commercial) == 15.0
    assert pws.opening_pace(ProposalWriterRequest(), m380(), stored) == 15.0
    assert pws.short_bid_mode(ProposalWriterRequest(target_budget=6000), discovery="", constraints="", commercial=stored) is True


def _context(session) -> str:
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=125)
    proposal = Proposal(client_id=client.id, title="Golden Proposal")
    return pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(), session=session)


def test_prompt_shows_the_resolved_weekly_pace_as_today(db_session, monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _s, _k, _organization=None: {"default_weekly_hours": 15})
    context = _context(db_session)
    assert '"default_weekly_hours": 15\n' in context and '"default_weekly_hours": 15.0' not in context
    assert "Opening delivery pace: 15 hours/week (fixed by the app)." in context
    with_commercial(db_session, weekly_pace_hours=12)
    context = _context(db_session)
    assert '"default_weekly_hours": 12\n' in context
    assert "Opening delivery pace: 12 hours/week (fixed by the app)." in context


def test_prompt_adds_no_pace_key_the_config_does_not_hold(db_session, monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _s, _k, _organization=None: {"hermes_profile": "p"})
    assert "default_weekly_hours" not in _context(db_session)


def _new_proposal(session) -> Proposal:
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Quote defaults")
    stamp_new_proposal(session, proposal)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def test_new_proposal_quote_defaults_from_settings(db_session) -> None:
    existing = _new_proposal(db_session)
    assert quote.effective_terms(existing, None) == QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only")
    with_commercial(db_session, quote_defaults=QuoteTerms(term_months=24, renewal="end", deposit_basis="labor_only"))
    new = _new_proposal(db_session)
    assert quote.effective_terms(new, None) == QuoteTerms(term_months=24, renewal="end", deposit_basis="labor_only")
    db_session.refresh(existing)
    assert quote.effective_terms(existing, None) == QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only")
