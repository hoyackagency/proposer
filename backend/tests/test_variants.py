from app.models import Campaign
from app.schemas.proposal_writer import ProposalDraft
from app.services.variants import registry


def test_default_variant_is_hoyack() -> None:
    assert registry.get_variant(None).key == "hoyack_consultative"
    assert registry.get_variant("").key == "hoyack_consultative"
    assert registry.get_variant("   ").key == "hoyack_consultative"


def test_unknown_variant_falls_back_to_default() -> None:
    assert registry.get_variant("nope").key == "hoyack_consultative"


def test_campaign_without_variant_resolves_to_hoyack() -> None:
    assert registry.variant_for_campaigns([Campaign(name="Legacy")]).key == "hoyack_consultative"


def test_no_campaigns_resolves_to_hoyack() -> None:
    assert registry.variant_for_campaigns([]).key == "hoyack_consultative"


def test_hoyack_variant_agent_key_is_proposal_writer() -> None:
    hoyack = registry.get_variant("hoyack_consultative")
    assert hoyack.agent_key == "proposal_writer"
    assert hoyack.draft_model is ProposalDraft


def test_existing_campaigns_default_to_hoyack_variant_column() -> None:
    """Rows created before the migration must not silently change behavior."""
    assert Campaign(name="Pre-existing").variant == "hoyack_consultative"
