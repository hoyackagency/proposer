"""A rate of 0 means "do not show prices": the marker a draft keeps, and the live choice of the settings."""

import pytest

from app.models import Client
from app.schemas.org_settings import OrgSettings
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft
from app.services import commercial
from app.services.commercial import draft_hides_prices, hides_prices_now
from tests.settings_fixtures import HOYACK_SETTINGS, make_proposal


def _settings(rate: float | None) -> OrgSettings:
    # model_copy does not validate: the settings page accepts 0 only in a later release step.
    return HOYACK_SETTINGS.model_copy(
        update={"commercial": HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": rate})})


@pytest.mark.parametrize(("own", "client_rate", "workspace", "level"), [
    (0, 175, 150, "proposal"),
    (None, 0, 150, "client"),
    (None, None, 0, "workspace"),
    (0, 0, 0, "proposal"),
    (160, 0, 0, None),
    (None, 175, 0, None),
    (None, None, 150, None),
    (None, None, None, None),
])
def test_the_first_level_with_a_rate_decides(db_session, monkeypatch, own, client_rate, workspace, level):
    proposal = make_proposal(db_session, None)
    proposal.billing_rate_override = own
    db_session.get(Client, proposal.client_id).billing_rate = client_rate
    monkeypatch.setattr(commercial, "get_org_settings", lambda session, of: _settings(workspace))
    assert hides_prices_now(db_session, proposal) == level


def test_the_marker_is_saved_only_when_true():
    assert "prices_hidden" not in PricingCostModel().model_dump()
    assert "prices_hidden" not in PricingCostModel().model_dump_json()
    hidden = PricingCostModel(billing_rate=0, prices_hidden=True)
    assert hidden.model_dump(mode="json")["prices_hidden"] is True
    assert PricingCostModel.model_validate_json(hidden.model_dump_json()).prices_hidden is True


def test_the_marker_is_not_offered_to_the_model():
    assert "prices_hidden" not in PricingCostModel.model_json_schema()["properties"]


def test_a_draft_hides_prices_only_by_its_marker():
    assert draft_hides_prices(None) is False
    assert draft_hides_prices(ProposalDraft.model_construct(pricing_model=None)) is False
    # Free or unpriced work has no money either, and is not hidden.
    assert draft_hides_prices(ProposalDraft.model_construct(pricing_model=PricingCostModel(billing_rate=0, total_budget=0))) is False
    assert draft_hides_prices(ProposalDraft.model_construct(pricing_model=PricingCostModel(prices_hidden=True))) is True


@pytest.mark.parametrize("text", [commercial.PRICES_NOT_SHOWN, commercial.SUPPORT_PRICE_NOT_SHOWN])
def test_client_text_for_a_hidden_price_states_no_amount_and_never_says_free(text):
    assert "$" not in text
    assert not any(word in text.lower() for word in ("free", "no charge", "at no cost", "complimentary"))
