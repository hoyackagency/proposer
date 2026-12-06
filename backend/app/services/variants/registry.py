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


RETIRED_VARIANT_KEYS = frozenset({"thunderstaff_subscription"})
RETIRED_VARIANT_REFUSAL = (
    "Campaign {name!r} uses the retired variant {key!r}, which is no longer written. Detach it from the proposal "
    "(PATCH the proposal's campaign_ids_json without it; adding another campaign or offering beside it is not enough), "
    "then write again."
)
RETIRED_VARIANT_WRITE_REFUSAL = "variant {key!r} is retired and cannot be set on a campaign or offering"


class RetiredVariantError(ValueError):
    """A write was attempted for a proposal whose campaign uses a retired variant."""


def is_retired(key: object) -> bool:
    return isinstance(key, str) and key.strip() in RETIRED_VARIANT_KEYS


def retired_variant_campaign(campaigns: list[Campaign]) -> Campaign | None:
    """The first campaign whose variant is retired, wherever it stands in the list."""
    for campaign in campaigns:
        if is_retired(getattr(campaign, "variant", None)):
            return campaign
    return None


def refuse_retired_variant(campaigns: list[Campaign]) -> None:
    campaign = retired_variant_campaign(campaigns)
    if campaign is not None:
        raise RetiredVariantError(
            RETIRED_VARIANT_REFUSAL.format(name=campaign.name, key=campaign.variant.strip())
        )
