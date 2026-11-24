"""Shared helpers for the identity tests (Unified Settings step 6).

``SEED_EXECUTIVE_SIGNATURE`` and ``SEED_UPWORK_SIGNATURE`` are today's signature blocks typed out, so a change to the
seed shows up as a failing test. ``identity(**changes)`` is the seed identity with the changes, ``identity_body`` its
JSON (a whole PATCH /settings/identity body), and ``other_identity()`` a made-up organization that shares nothing with
the seed.
"""

from app.schemas.org_settings import BrandColors, IdentitySettings, PhoneLine, SignatureBlock
from app.services.org_settings_seed import seed_identity

SEED_EXECUTIVE_SIGNATURE = """-Brandon Cross
CEO, Hoyack LLC
brandon@hoyack.com
(210)639-8324 - Cell
(512) 967-3270 - Office

Schedule a meeting:
https://calendly.com/hoyack"""

SEED_UPWORK_SIGNATURE = "-Brandon Cross\nCEO, Hoyack LLC"


def identity(**changes) -> IdentitySettings:
    """The seed identity with `changes` laid over it, validated."""
    return IdentitySettings.model_validate({**seed_identity().model_dump(), **changes})


def identity_body(**changes) -> dict:
    """The JSON of `identity(**changes)`: a whole identity group, as PATCH /settings/identity takes it."""
    return identity(**changes).model_dump(mode="json")


def other_identity() -> IdentitySettings:
    """Another organization's identity: its own signature (no scheduling link), address, website, footer and colours."""
    return IdentitySettings(
        prepared_by="Nora West",
        legal_name="Northwind Consulting, LLC",
        address_lines=["40 Harbor Street", "Portland, Maine 04101"],
        website="www.northwind.example",
        footer="Northwind Consulting, LLC · Confidential",
        logo_light=None,
        logo_dark=None,
        colors=BrandColors(primary="#14365C", accent="#1F5FA8", highlight="#B35C00"),
        signature=SignatureBlock(name="Nora West", title="Principal, Northwind Consulting", email="nora@northwind.example",
                                 phones=[PhoneLine(number="(207) 555-0142", label="Office")], scheduling_url=None),
        signature_history=[],
        address_history=[],
    )
