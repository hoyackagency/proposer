import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.db import get_session
from app.main import app
from app.models import OrgSettingsRow
from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import INTERNAL_PROFILE_FIELDS
from app.services import company_profile as cp
from app.services import settings_store
from tests.settings_fixtures import bound_key, http, key, person, signed_in  # noqa: F401


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield s, TestClient(app)
        finally:
            app.dependency_overrides.clear()


@pytest.fixture
def default_msa(tmp_path, monkeypatch) -> None:
    """A stand-in MSA-2026.md in a temporary template directory, so creating a proposal passes its template check.

    POST /proposals validates the proposal's template (the default, MSA-2026.md) against the directory
    msa_template_service resolves from the repo root: the owner's gitignored docs/ (mounted read-only at /docs in
    Docker). On a checkout without it the route answers 400 "MSA template not found" before any proposal exists.
    """
    import app.services.msa_template_service as service

    monkeypatch.setattr(service, "DOCS_DIR", tmp_path)
    (tmp_path / service.DEFAULT_MSA_FILENAME).write_text("# **Master Services Agreement**\n", encoding="utf-8")


def test_default_profile_has_the_owner_entries_and_policies() -> None:
    profile = cp.DEFAULT_PROFILE
    assert [e.id for e in profile.past_performance] == ["fintech-platform", "pharma-dea-automation", "sage-expertise", "local-service-automation"]
    assert len(profile.policies) == 5 and any("warrant" in p.lower() for p in profile.policies)
    assert all(not e.may_name_client for e in profile.past_performance)
    assert profile.default_support_annual_percent == 15.0


def test_get_reads_without_writing_and_put_writes_one_version(db) -> None:
    s, http = db
    assert http.get("/api/v1/company-profile").json()["policies"] == cp.DEFAULT_PROFILE.policies
    assert s.exec(select(OrgSettingsRow)).first() is None
    body = cp.DEFAULT_PROFILE.model_dump(mode="json") | {"policies": ["Only this policy."]}
    assert http.put("/api/v1/company-profile", json=body).status_code == 200
    assert cp.get_profile(s, None).policies == ["Only this policy."]
    assert settings_store.history(s, None)[0].settings_group == "company_profile"


def test_a_member_reads_the_profile_without_internal_pricing(signed_in) -> None:
    body = signed_in(person("member")).get("/api/v1/company-profile").json()
    assert INTERNAL_PROFILE_FIELDS.isdisjoint(body) and body["prepared_by"] == "Brandon Cross"
    assert signed_in(key()).get("/api/v1/company-profile").json()["rate_floor"] == 175.0


def test_a_bound_key_reads_internal_pricing_only_when_its_membership_is_an_owners(signed_in) -> None:
    for membership_role in ("member", "viewer"):
        read = signed_in(bound_key(), membership_role).get("/api/v1/company-profile")
        assert read.status_code == 200 and INTERNAL_PROFILE_FIELDS.isdisjoint(read.json())
    assert signed_in(bound_key(), "owner").get("/api/v1/company-profile").json()["rate_floor"] == 175.0


def test_only_an_owner_replaces_the_profile(signed_in) -> None:
    body = cp.DEFAULT_PROFILE.model_dump(mode="json")
    assert signed_in(person("member")).put("/api/v1/company-profile", json=body).json()["code"] == "insufficient_role"
    assert signed_in(key()).put("/api/v1/company-profile", json=body).json()["code"] == "machine_key_read_only"
    assert signed_in(person("owner")).put("/api/v1/company-profile", json=body | {"prepared_by": "Desk"}).status_code == 200


def test_duplicate_ids_are_rejected(db) -> None:
    s, http = db
    body = cp.DEFAULT_PROFILE.model_dump()
    body["past_performance"].append(dict(body["past_performance"][0]))
    assert http.put("/api/v1/company-profile", json=body).status_code == 422


def test_new_proposals_take_the_company_default_support_percent(db, default_msa) -> None:
    from app.models import Client

    s, http = db
    body = http.get("/api/v1/company-profile").json()
    body["default_support_annual_percent"] = 12
    http.put("/api/v1/company-profile", json=body)
    c = Client(company_name="C"); s.add(c); s.commit()
    created = http.post("/api/v1/proposals", json={"client_id": str(c.id), "title": "T"}).json()
    assert created["support_annual_percent"] == 12
    explicit = http.post("/api/v1/proposals", json={"client_id": str(c.id), "title": "T2", "support_annual_percent": 0}).json()
    assert explicit["support_annual_percent"] == 0


def test_labor_cost_rates_default_none_and_validated():
    assert CompanyProfile.model_validate({"policies": []}).labor_cost_rates is None  # old stored JSON still loads
    assert CompanyProfile(labor_cost_rates={"senior": 80}).labor_cost_rates == {"senior": 80}
    with pytest.raises(ValueError):
        CompanyProfile(labor_cost_rates={"senior": -1})
    with pytest.raises(ValueError):
        CompanyProfile(labor_cost_rates={"janitor": 5})


def test_the_profile_carries_facts_through_a_full_replace(db) -> None:
    """OD-5: the facts list is part of the profile; PUT /company-profile stores it and a write without it clears it."""
    s, http = db
    assert http.get("/api/v1/company-profile").json()["facts"] == []
    body = cp.DEFAULT_PROFILE.model_dump(mode="json") | {"facts": [" ISO 27001 certified since 2021. ", ""]}
    assert http.put("/api/v1/company-profile", json=body).status_code == 200
    assert cp.get_profile(s, None).facts == ["ISO 27001 certified since 2021."]
    assert settings_store.get_org_settings(s, None).writer.facts == ["ISO 27001 certified since 2021."]
    too_long = http.put("/api/v1/company-profile", json=body | {"facts": ["x" * 301]})
    assert too_long.status_code == 422


def test_the_profile_docstring_names_no_vendor() -> None:
    assert "Hoyack" not in (CompanyProfile.__doc__ or "")
