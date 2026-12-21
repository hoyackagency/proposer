"""Shared helpers for the settings store tests (Unified Settings step 3).

Import the names a test needs, fixtures included (``from tests.settings_fixtures import http  # noqa: F401``); there is
no ``pytest_plugins`` entry. ``KINDS`` is what the autouse fake of ``app.core.auth.organization_kind`` in conftest.py
answers: ACME and GLOBEX are internal organizations, CLIENT_ORG a client, any other id unknown.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from northstar_auth import Person, Principal
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.models import Client, Proposal, SettingsEvent
from app.schemas.org_settings import (
    BrandColors, CommercialSettings, ContractSettings, DocumentDefaults, FixedPriceTerms, HourlyTerms,
    IdentitySettings, InternalPricingSettings, MethodPaymentTerms, MsaFieldSettings, OrgSettings, PhoneLine,
    SignatureBlock, SubscriptionTerms, VisualsSettings, from_profile,
)
from app.schemas.quote import QuoteTerms
from app.services.profile_defaults import DEFAULT_PROFILE
from app.services.settings_store import Actor, ensure_null_row, ensure_org_row, get_org_settings, write_group

ACME, GLOBEX, CLIENT_ORG = uuid4(), uuid4(), uuid4()
KINDS: dict[UUID, str] = {ACME: "internal", GLOBEX: "internal", CLIENT_ORG: "client"}
# Each organization's owner membership (core.organization_owner) and people's memberships (core.active_membership),
# answered by the conftest's _organization_owners fixture: the unit suite has no `core` (app/services/owners.py).
ACME_OWNER, GLOBEX_OWNER, CLIENT_ORG_OWNER = uuid4(), uuid4(), uuid4()
OWNERS: dict[UUID, UUID] = {ACME: ACME_OWNER, GLOBEX: GLOBEX_OWNER, CLIENT_ORG: CLIENT_ORG_OWNER}
PEOPLE: dict[tuple[UUID, UUID], UUID] = {}
OLIVE = Actor(str(uuid4()), "Olive Owner")

_PRINCIPAL_HEADER = "X-Test-Principal"


def events(session: Session) -> list[SettingsEvent]:
    """Every settings event, by organization and then version."""
    return list(session.exec(select(SettingsEvent).order_by(SettingsEvent.organization_id, SettingsEvent.version)).all())


def make_proposal(session: Session, organization_id: UUID | None) -> Proposal:
    """A committed proposal of the organization, with a client of the same organization (fk_proposal_organization_client)."""
    client = Client(company_name="Acme", organization_id=organization_id)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Settings test", organization_id=organization_id)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def person(role: str, organization_id: UUID = ACME) -> Principal:
    """A signed-in person of the organization with the role."""
    someone = Person(person_id=uuid4(), email=f"{role}@acme.test", display_name=f"{role.title()} Person",
                     platform_role="user")
    return Principal(person=someone, organization_id=organization_id, organization_slug="acme", role=role, via="user")


def key(role: str = "member", organization_id: UUID = ACME) -> Principal:
    """One of this app's machine keys (`prop_`), with no person."""
    return Principal(person=None, organization_id=organization_id, organization_slug="acme", role=role, via="api_key")


def bound_key(role: str = "member", organization_id: UUID = ACME) -> Principal:
    """A membership-bound (private-only) Updraft key: it acts for one person. ``role`` is the key's own role; pass the
    bound membership's role to ``signed_in(principal, membership_role=...)``."""
    someone = Person(person_id=uuid4(), email="bound@acme.test", display_name="Bound Person", platform_role="user")
    return Principal(person=someone, organization_id=organization_id, organization_slug="acme", role=role, via="api_key")


@pytest.fixture
def http():
    """A client of the app with sign-in off, on the test's in-memory module engine (conftest isolated_global_engine).

    The request session is the app's own get_session on that engine, so a request sees what db_session wrote and a
    signed-in request keeps its organization scope.
    """
    app.dependency_overrides.clear()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


class _Auth:
    """Stands in for northstar-auth: each client sends the id of its principal in a test header."""

    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}
        self.bound_roles: dict[str, str] = {}

    def get_principal(self, request) -> Principal:
        return self.principals[request.headers[_PRINCIPAL_HEADER]]

    def check_app(self, principal: Principal, app_key: str, *_needed) -> None:
        return None

    def membership(self, _session, organization_id: UUID, *, person_id: UUID | None = None, **_):
        """core.active_membership as the principal's role makes it (the unit suite has no `core`)."""
        for principal in self.principals.values():
            if principal.person is not None and principal.person.person_id == person_id \
                    and principal.organization_id == organization_id:
                return SimpleNamespace(id=None, role=principal.role)
        return None

    def bound(self, _session, bearer: str, organization_id: UUID, person_id: UUID):
        """The membership a bound key is tied to, as signed_in(..., membership_role=...) set it (no real key here)."""
        principal = self.principals.get(bearer)
        if principal is None or principal.organization_id != organization_id or principal.person is None \
                or principal.person.person_id != person_id:
            return None
        return SimpleNamespace(id=None, role=self.bound_roles[bearer])


@pytest.fixture
def signed_in(http, monkeypatch):
    """signed_in(principal) -> a client whose every request is that principal's, with sign-in on.

    For a membership-bound key (``bound_key()``) pass ``membership_role``, the role of the membership the key is tied
    to: the client then sends a bearer, and require_caller's bound_membership answers with that role.

    As tests/test_auth_routes.py does: SUPABASE_URL is set and get_auth answers with the principal. A person's
    membership is the principal's role, so require_caller's membership check passes without `core`. Several clients
    may be live in one test; each keeps its own principal.
    """
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    real_get_auth = auth.get_auth  # the cache is the real one's, as in sign_in_on
    real_get_auth.cache_clear()
    fake = _Auth()
    monkeypatch.setattr(auth, "get_auth", lambda: fake)
    monkeypatch.setattr(auth, "resolve_membership", fake.membership)
    monkeypatch.setattr(auth, "bound_membership", fake.bound)

    def sign_in(principal: Principal, membership_role: str | None = None) -> TestClient:
        name = str(len(fake.principals))
        fake.principals[name] = principal
        headers = {_PRINCIPAL_HEADER: name}
        if membership_role is not None:
            fake.bound_roles[name] = membership_role
            headers["Authorization"] = f"Bearer {name}"
        return TestClient(app, headers=headers)

    yield sign_in
    real_get_auth.cache_clear()


# Today's values for every group, written out so a change to the seed shows up as a failing test, not a silent move of
# the goldens (writer comes from the default profile). tests/test_settings_fixtures.py holds it equal to seed_settings().
HOYACK_SETTINGS = from_profile(DEFAULT_PROFILE, CommercialSettings(
        default_billing_rate=125,
        default_support_annual_percent=15.0,
        payment_terms=MethodPaymentTerms(
            hourly=HourlyTerms(advance_percent=20, net_days=None),
            fixed_price=FixedPriceTerms(deposit_percent=20, net_days=30),
            subscription=SubscriptionTerms(net_days=15),
        ),
        weekly_pace_hours=15,
        max_pace_hours=40,
        short_bid_budget_max=10000,
        quote_defaults=QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only"),
        validity_days=None,
    )).model_copy(update={
        "internal_pricing": InternalPricingSettings(upwork_fee_percent=10.0, rate_floor=175.0, labor_cost_rates=None),
        "identity": IdentitySettings(
            prepared_by="Brandon Cross", legal_name="Hoyack, LLC",
            address_lines=["118 Broadway", "Suite 221", "San Antonio, Texas 78205"], website="www.hoyack.com",
            footer="Hoyack, LLC · Confidential", logo_light=None, logo_dark=None,
            colors=BrandColors(primary="#0F1B3D", accent="#4465FB", highlight="#F76A0C"),
            signature=SignatureBlock(
                name="Brandon Cross", title="CEO, Hoyack LLC", email="brandon@hoyack.com",
                phones=[PhoneLine(number="(210)639-8324", label="Cell"),
                        PhoneLine(number="(512) 967-3270", label="Office")],
                scheduling_url="https://calendly.com/hoyack"),
            signature_history=[], address_history=[]),
        "contract": ContractSettings(default_msa_template="MSA-2026.md", msa_field_defaults=MsaFieldSettings(
            governing_law_state="Texas", forum_location="Bexar County, Texas", initial_term_months=12,
            renewal_term_months=12, termination_notice_days=30, transition_assistance_days=30,
            strategic_extension_months=6, material_transition_percent=25, project_manager="Brandon Cross")),
        "visuals": VisualsSettings(
            style_prompt=(
                "Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric "
                "shapes, gentle depth, crisp edges, subtle glow. Limited palette: deep navy (#0B1B3F) background, "
                "electric blue (#4463F4), white, and a touch of warm amber (#F5A524). Calm, confident, uncluttered."
            ),
            scene_direction=(
                "Show the workflow through concrete objects in the client's world. Trace the flow of work between them "
                "with luminous electric blue connections. Use a single warm amber highlight at the focal point."
            )),
        "document_defaults": DocumentDefaults(
            proposal_template="default", document_profile="general", bidding_methodology="sfp", pricing_method="auto",
            upwork_safe=False, include_charts=True, include_glance=True, include_visuals=True,
            hide_scope_limitations=False, source_backed=False),
    })

_TEST_ACTOR = Actor("test", "Test")


def seed_hoyack_settings(target: Session | Engine, organization_id: UUID | None = None) -> None:
    """The settings row of the organization (None: the null row) at the seeded values, as init_db leaves it.

    `target` is a session or an engine; an engine gets a session of its own. Tests that build their own engine call
    this on it, since only the module engine is seeded for them (the autouse conftest fixture hoyack_settings).
    """
    if isinstance(target, Engine):
        with Session(target) as session:
            seed_hoyack_settings(session, organization_id)
        return
    ensure_null_row(target)  # an internal organization's row starts as a copy of it
    if organization_id is not None:
        ensure_org_row(target, organization_id)


def with_commercial(session: Session, organization_id: UUID | None = None, **fields) -> CommercialSettings:
    """The organization's commercial group with `fields` changed and the rest as stored (None: the null row)."""
    current = get_org_settings(session, organization_id).commercial
    changed = CommercialSettings.model_validate({**current.model_dump(), **fields})
    write_group(session, organization_id, "commercial", changed, expected_version=None, actor=_TEST_ACTOR)
    return get_org_settings(session, organization_id).commercial


def with_internal_pricing(session: Session, organization_id: UUID | None = None, **fields) -> InternalPricingSettings:
    """The organization's internal pricing group with `fields` changed and the rest as stored."""
    current = get_org_settings(session, organization_id).internal_pricing
    changed = InternalPricingSettings.model_validate({**current.model_dump(), **fields})
    write_group(session, organization_id, "internal_pricing", changed, expected_version=None, actor=_TEST_ACTOR)
    return get_org_settings(session, organization_id).internal_pricing


@pytest.fixture
def owner_client(signed_in) -> TestClient:
    """A client signed in as an owner of ACME. A test module imports it with `http` and `signed_in`, which it needs."""
    return signed_in(person("owner"))
