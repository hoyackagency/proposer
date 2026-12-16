"""The windows of the plans' generation limits (BILL-08, BILL-09, ACC-11, ACC-12; phase 3, D-17, D-18, D-19).

Sales Rep (`starter`) counts its full generations in the Stripe billing period; Founder (`founder`) in any rolling 24
hours. Both read the period from `core.organization_entitlement` (app.core.auth.organization_entitlement).

The unit tests run on SQLite, and on Postgres when PIPELINE_DATABASE_URL is set (tests/test_generation_usage.py's
fixtures). The tests marked ``spine`` build the shared database from the spine checkout (tests/spine_db.py) and need
AUTH_TEST_POSTGRES_URL and SPINE_PATH; without them they are skipped, and the skip reason says which.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlmodel import Session

from app.models import GenerationUsage
from app.services import generation_usage
from tests import spine_db
from tests.test_generation_usage import ACME, _proposal, api, engine, plans  # noqa: F401  (fixtures)

PER_MONTH = generation_usage.LIMIT

spine = pytest.mark.skipif(
    not spine_db.AVAILABLE,
    reason="needs AUTH_TEST_POSTGRES_URL and SPINE_PATH (a northstar-spine checkout with migrations 0023 to 0025)")


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the tests set plans through ``plans``, or read the real
    `core`."""


@pytest.fixture(autouse=True)
def _organization_kinds():
    """Overrides tests/conftest.py's fake of the same name: the `spine` tests read the kind from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_owners():
    """Overrides tests/conftest.py's fake of the same name: the `spine` tests read owners from the real `core`."""


def entitled(key: str = "starter", name: str = "Sales Rep", *, start: datetime | None = None,
             end: datetime | None = None, status: str | None = "active", **limits: int):
    """The plan a workspace is on, with the subscription's billing period: what app.core.auth.organization_entitlement
    answers."""
    from app.core.auth import EntitledPlan

    return EntitledPlan(key=key, name=name, limits=limits, status=status, current_period_end=end,
                        subscription_status=status, current_period_start=start)


def sales_rep(start: datetime | None, end: datetime | None):
    return entitled("starter", "Sales Rep", start=start, end=end, **{PER_MONTH: 5})


def _row(engine, created_at: datetime, organization=ACME, kind: str = "write") -> None:
    """One counted generation made at ``created_at``, whichever proposal."""
    with Session(engine) as session:
        session.add(GenerationUsage(organization_id=organization, written_proposal_id=uuid4(), agent_run_id=uuid4(),
                                    kind=kind, created_at=created_at))
        session.commit()


def _write(api, proposal_id):
    return api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                    json={"input_text": "Notes."})


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


# --- the tracer: Sales Rep, the billing period, one route ----------------------------------------------------------

def test_the_sixth_sales_rep_generation_is_refused_until_the_billing_period_ends(api, engine, plans):
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    plans["default"] = sales_rep(start, end)
    for days in (9, 7, 5, 3, 1):
        _row(engine, now - timedelta(days=days))

    refused = _write(api, _proposal(engine))

    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"]) == (
        "generation_limit_reached", PER_MONTH, 5, 5)
    assert detail["resets_at"] == _iso(end)  # the end of the period, to the microsecond: nothing is rounded
    assert (detail["plan"], detail["plan_name"]) == ("starter", "Sales Rep")


def test_the_same_request_is_accepted_when_the_five_generations_belong_to_the_period_before(api, engine, plans):
    now = datetime.now(timezone.utc)
    for days in (9, 7, 5, 3, 1):
        _row(engine, now - timedelta(days=days))
    plans["default"] = sales_rep(now - timedelta(hours=12), now + timedelta(days=30))  # the renewal moved the period on

    accepted = _write(api, _proposal(engine))

    assert accepted.status_code == 202, accepted.text


# --- the reader of core.organization_entitlement ----------------------------------------------------------------

class _Refusal(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


class _NoEntitlementFunction:
    """A connection to a `core` older than migration 0024: the entitlement function is not there (SQLSTATE 42883)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, *args, **kwargs):
        raise ProgrammingError("select", {}, _Refusal("42883"))


def test_without_the_entitlement_function_the_plan_is_read_with_no_subscription_fields(monkeypatch, caplog):
    """Proposer still starts against a database that predates migration 0024: the plan reader answers, the period
    is unknown, and the missing function is said once."""
    from northstar_auth import Plan

    from app.core import auth
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(auth, "_connect", _NoEntitlementFunction)
    monkeypatch.setattr(auth, "plan_for", lambda connection, organization_id: Plan(
        "free", "Free", {"proposals_per_month": 3}, status="active"))
    monkeypatch.setattr(auth, "_entitlement_missing_logged", False)

    first, second = auth.organization_entitlement(ACME), auth.organization_entitlement(ACME)

    assert (first.key, first.limit("proposals_per_month"), first.status) == ("free", 3, "active")
    assert (first.current_period_start, first.current_period_end, first.subscription_status) == (None, None, None)
    assert second == first
    assert caplog.text.count("auth.entitlement_unavailable") == 1


def test_any_other_database_error_is_not_read_as_no_period(monkeypatch):
    from app.core import auth
    from app.core.config import get_settings

    class Denied(_NoEntitlementFunction):
        def execute(self, statement, *args, **kwargs):
            raise ProgrammingError("select", {}, _Refusal("42501"))

    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(auth, "_connect", Denied)
    with pytest.raises(ProgrammingError):
        auth.organization_entitlement(ACME)


def test_no_entitlement_with_sign_in_off():
    from app.core import auth

    assert auth.organization_entitlement(ACME) is None


# --- against the real `core` (migrations 0023 to 0025) ---------------------------------------------------------------

from tests.test_auth_postgres import _bearer, _work, app_engine, client, superuser, world  # noqa: E402,F401


def _subscribe(superuser, organization, plan: str, status: str, start: datetime | None, end: datetime | None) -> None:
    with superuser.begin() as conn:
        conn.execute(text(
            "INSERT INTO core.organization_billing (organization_id, plan_key, status, current_period_start, "
            "current_period_end, stripe_customer_id, stripe_subscription_id) "
            "VALUES (:org, :plan, :status, :start, :end, :customer, :subscription)"),
            {"org": organization, "plan": plan, "status": status, "start": start, "end": end,
             "customer": f"cus_{organization.hex[:12]}", "subscription": f"sub_{organization.hex[:12]}"})


def _client_workspace(world, slug: str = "shop"):
    """A client workspace on the app, and one of its members' headers. Only an internal organization may be given the
    `proposer` app, so the kind is allowed first, as tests/test_auth_postgres.py does."""
    world.run("UPDATE core.apps SET allowed_kinds = '{internal,client}' WHERE key = 'proposer'")
    organization = world.organization(slug, kind="client", apps=())
    world.set_app(organization)
    return organization, _bearer(world.member(organization, f"sam@{slug}.test", "member"))


@spine
def test_core_organization_entitlement_returns_the_plan_and_the_billing_period(client, world, superuser):
    from app.core import auth

    shop, _ = _client_workspace(world)
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    assert auth.organization_entitlement(shop).key == "none"  # nothing subscribed
    _subscribe(superuser, shop, "starter", "trialing", start, end)

    entitlement = auth.organization_entitlement(shop)

    assert (entitlement.key, entitlement.name, entitlement.limit(PER_MONTH)) == ("starter", "Sales Rep", 5)
    assert (entitlement.subscription_status, entitlement.status) == ("trialing", "trialing")
    assert (entitlement.current_period_start, entitlement.current_period_end) == (start, end)
    assert entitlement.cancel_at_period_end is False


@spine
def test_a_sales_rep_workspace_in_the_real_core_is_refused_its_sixth_generation_until_the_period_ends(
        client, world, superuser, app_engine):
    shop, sam = _client_workspace(world)
    _, proposal_id = _work(client, sam, "Portal")
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    _subscribe(superuser, shop, "starter", "active", start, end)
    for days in (9, 7, 5, 3, 1):
        _row(app_engine, now - timedelta(days=days), organization=shop)

    refused = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", headers=sam,
                          json={"input_text": "Notes."})
    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"], detail["resets_at"]) == (
        "generation_limit_reached", PER_MONTH, 5, 5, _iso(end))

    with superuser.begin() as conn:  # the renewal: a new period, and the five belong to the one before
        conn.execute(text("UPDATE core.organization_billing SET current_period_start = :start, "
                          "current_period_end = :end WHERE organization_id = :org"),
                     {"org": shop, "start": now - timedelta(hours=12), "end": now + timedelta(days=30)})
    accepted = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", headers=sam,
                           json={"input_text": "Notes."})
    assert accepted.status_code == 202, accepted.text
