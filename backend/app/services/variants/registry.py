from app.models import Campaign
from app.services.variants.base import ProposalVariant
from app.services.variants.hoyack import HOYACK
from app.services.variants.thunderstaff import THUNDERSTAFF

DEFAULT_VARIANT_KEY = HOYACK.key

_VARIANTS: dict[str, ProposalVariant] = {
    HOYACK.key: HOYACK,
    THUNDERSTAFF.key: THUNDERSTAFF,
}


def register(variant: ProposalVariant) -> None:
    _VARIANTS[variant.key] = variant


def known_variant_keys() -> list[str]:
    return sorted(_VARIANTS)


def get_variant(key: str | None) -> ProposalVariant:
    """Resolve a variant key, falling back to Hoyack for unknown or blank keys."""
    return _VARIANTS.get((key or "").strip() or DEFAULT_VARIANT_KEY, _VARIANTS[DEFAULT_VARIANT_KEY])


def variant_for_campaigns(campaigns: list[Campaign]) -> ProposalVariant:
    """First campaign naming a non-default variant wins; otherwise Hoyack.

    Campaigns created before variants existed have no attribute set, so
    getattr guards against rows loaded from an un-migrated table.
    """
    for campaign in campaigns:
        key = (getattr(campaign, "variant", "") or "").strip()
        if key and key != DEFAULT_VARIANT_KEY:
            return get_variant(key)
    return get_variant(DEFAULT_VARIANT_KEY)
