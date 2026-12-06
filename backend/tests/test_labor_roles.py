from decimal import Decimal

import pytest
from sqlmodel import select

from app.models import LaborRole
from app.services.offer_templates.labor_roles import effective_hourly_cost
from tests.offer_template_api import BAD_JSON_NUMBERS, JSON, clients, offer_templates_on  # noqa: F401
from tests.settings_fixtures import GLOBEX, http, signed_in  # noqa: F401

R = "/api/v1/labor-roles"

def test_effective_hourly_cost():
    assert effective_hourly_cost(LaborRole(key="l1", name="L1", hourly_cost=Decimal("50"))) == Decimal("50.00")
    derived = LaborRole(key="l2", name="L2", annual_loaded_cost=Decimal("104000"), annual_paid_hours=Decimal("2080"),
                        productive_utilization=Decimal("0.8"))
    assert effective_hourly_cost(derived) == Decimal("62.50")          # 104000 / (2080 * 0.8)
    assert effective_hourly_cost(LaborRole(key="l3", name="L3", annual_loaded_cost=Decimal("104000"))) is None
    zero_hours = LaborRole(key="l4", name="L4", annual_loaded_cost=Decimal("104000"), annual_paid_hours=Decimal("0"),
                           productive_utilization=Decimal("0.8"))
    assert effective_hourly_cost(zero_hours) is None                   # no division by zero

def test_labor_roles_over_http(signed_in, offer_templates_on):                          # FT-05
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    body = {"key": "l2", "name": "Level 2", "annual_loaded_cost": "104000", "annual_paid_hours": "2080",
            "productive_utilization": "0.8", "bill_rate": "150"}
    assert acme.member.post(R, json=body).status_code == 403
    made = acme.owner.post(R, json=body)
    assert made.status_code == 201 and Decimal(made.json()["effective_hourly_cost"]) == Decimal("62.50")
    assert acme.owner.post(R, json=body).json()["code"] == "labor_role_key_taken"       # 409
    role = f"{R}/{made.json()['id']}"
    assert Decimal(acme.owner.patch(role, json={"hourly_cost": "70"}).json()["effective_hourly_cost"]) == Decimal("70.00")
    seen = acme.member.get(role).json()
    assert seen["effective_hourly_cost"] is None and seen["hourly_cost"] is None and Decimal(seen["bill_rate"]) == 150
    assert acme.key.get(role).json()["hourly_cost"] is not None
    assert globex.owner.get(R).json() == []
    assert globex.owner.patch(role, json={"name": "X"}).json()["code"] == "labor_role_not_found"       # 404

@pytest.mark.parametrize("field, raw", [("hourly_cost", raw) for raw in BAD_JSON_NUMBERS] + [
    ("hourly_cost", "-1"), ("hourly_cost", '"70.125"'), ("annual_loaded_cost", "1e400"), ("annual_paid_hours", "NaN"),
    ("bill_rate", '" 150 "'), ("productive_utilization", "0"), ("productive_utilization", "1.5"),
    ("productive_utilization", "0.30000000000000004")])
def test_a_number_that_is_not_finite_or_exact_is_a_422_naming_the_field(signed_in, db_session, offer_templates_on, field, raw):
    owner = clients(signed_in).owner
    refused = owner.post(R, content='{"key": "l9", "name": "L9", "%s": %s}' % (field, raw), headers=JSON)
    assert refused.status_code == 422 and ["body", field] in [error["loc"] for error in refused.json()["detail"]]
    assert db_session.exec(select(LaborRole)).all() == []                               # never stored

def test_a_bad_number_beside_a_missing_field_is_still_a_422(signed_in, db_session, offer_templates_on):
    owner = clients(signed_in).owner
    refused = owner.post(R, content='{"hourly_cost": NaN}', headers=JSON)    # FastAPI echoes the whole body for the missing key
    assert refused.status_code == 422
    assert {tuple(error["loc"]) for error in refused.json()["detail"]} == {("body", "hourly_cost"), ("body", "key"), ("body", "name")}
    made = owner.post(R, json={"key": "l1", "name": "L1", "hourly_cost": "50"}).json()
    assert owner.patch(f"{R}/{made['id']}", content='{"hourly_cost": Infinity}', headers=JSON).status_code == 422
    assert db_session.exec(select(LaborRole)).one().hourly_cost == Decimal("50.00")
    for body in ({"name": None}, {"active": None}):                          # NOT NULL columns: a 422, never a 500
        assert owner.patch(f"{R}/{made['id']}", json=body).status_code == 422, body
    assert owner.patch(f"{R}/{made['id']}", json={"bill_rate": None}).status_code == 200

def test_a_concurrent_insert_of_the_same_key_is_a_409(db_session, monkeypatch):   # never a 500
    from sqlmodel import Session

    from app.schemas.offer_template import LaborRoleCreate
    from app.services.offer_templates import Refusal, labor_roles
    add = db_session.add
    def the_rival_commits_first(row):                     # after this writer's key check, before its insert
        with Session(db_session.get_bind()) as other:
            labor_roles.create_role(other, LaborRoleCreate(key="l1", name="Rival"))
        add(row)
    monkeypatch.setattr(db_session, "add", the_rival_commits_first)
    with pytest.raises(Refusal) as refused:
        labor_roles.create_role(db_session, LaborRoleCreate(key="l1", name="Mine"))
    assert (refused.value.status, refused.value.code) == (409, "labor_role_key_taken")
    assert [r.name for r in db_session.exec(select(LaborRole)).all()] == ["Rival"]
