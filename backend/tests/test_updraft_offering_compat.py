"""Updraft compatibility: what Updraft's GET /offerings reader sees of a templated offering (Updraft 981874b)."""
import re

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.models import Campaign
from tests.settings_fixtures import ACME, bound_key, http, key, person, seed_hoyack_settings, signed_in  # noqa: F401

A = "/api/v1"
UPDRAFT_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")  # updraft app/services/capability.py, _OFFERING_KEY
TEMPLATED = "zz_compat_managed"
LEGACY = {"name": "Managed DevOps", "profile": {"key": "managed_devops", "match_criteria": {  # one of Updraft's six
    "updraft_lanes": ["devops_cloud"], "exclude_signals": ["copywriting"]}}}


def updraft_row_problems(item: dict) -> list[str]:
    """Updraft's _offering_rows shape rules; any problem there is exit 2."""
    profile = item.get("profile")
    if not isinstance(profile, dict):
        return ["profile"]
    problems = [] if isinstance(profile.get("key"), str) and UPDRAFT_KEY.match(profile["key"]) else ["key"]
    criteria = profile.get("match_criteria", {})
    criteria = {} if criteria is None else criteria
    if not isinstance(criteria, dict):
        return problems + ["match_criteria"]
    for field in ("updraft_lanes", "include_signals", "exclude_signals"):
        values = criteria.get(field, [])
        values = [] if values is None else values
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            problems.append(field)
        elif field == "updraft_lanes" and not all(UPDRAFT_KEY.match(v) for v in values):
            problems.append("lane")
    return problems


def rows(client, **params) -> dict:
    response = client.get(f"{A}/offerings", params=params)
    assert response.status_code == 200
    return {row["profile"]["key"]: row for row in response.json()}


@pytest.fixture
def world(signed_in, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    seed_hoyack_settings(db_session, ACME)
    owner, member, updraft = signed_in(person("owner")), signed_in(key("member")), signed_in(bound_key(), "member")
    assert owner.post(f"{A}/offerings", json=LEGACY).status_code == 201
    assert owner.put(f"{A}/offering-templates/managed_services/activation", json={"enabled": True}).status_code == 200
    return owner, member, updraft, {"sample_key": "managed_it", "offering_key": TEMPLATED, "import_key": "compat-1"}


def test_an_imported_sample_is_invisible_to_updraft_and_cannot_be_activated_unpublished(world):
    owner, member, updraft, body = world
    before = rows(updraft)
    assert member.post(f"{A}/offerings/import-sample", json=body).status_code == 201
    assert rows(updraft) == before and set(before) == {"managed_devops"}
    row = rows(updraft, include_inactive="true")[TEMPLATED]
    assert row["is_active"] is False and updraft_row_problems(row) == []
    listed = {c["id"]: c["is_active"] for c in owner.get(f"{A}/campaigns").json()}
    assert listed[row["id"]] is False  # GET /campaigns lists every row, drafts included (record 9.8)
    for refused in (owner.patch(f"{A}/offerings/{TEMPLATED}", json={"is_active": True}),
                    owner.patch(f"{A}/campaigns/{row['id']}", json={"is_active": True})):
        assert refused.status_code == 409 and refused.json()["code"] == "offering_not_published"
    assert rows(updraft) == before


def test_a_key_updraft_binds_to_stays_a_legacy_offering(world):
    _owner, member, updraft, body = world
    before = rows(updraft)
    taken = member.post(f"{A}/offerings/import-sample",
                        json={**body, "sample_key": "managed_devops", "offering_key": "managed_devops"})
    assert taken.status_code == 409 and taken.json()["code"] == "offering_key_taken"
    legacy = member.get(f"{A}/offerings/managed_devops/commercial")
    assert legacy.status_code == 404 and legacy.json()["code"] == "offering_not_templated"
    assert rows(updraft) == before


def test_a_published_templated_offering_adds_one_well_formed_row_with_no_updraft_lanes(world, db_session):
    _owner, member, updraft, body = world
    before = rows(updraft)
    assert member.post(f"{A}/offerings/import-sample", json=body).status_code == 201
    campaign = db_session.exec(select(Campaign).where(Campaign.offering_key == TEMPLATED)).one()
    campaign.is_active = True  # what publishing does to the list (record 5.6); Part A2's test_publish_edit_republish proves it
    db_session.add(campaign)
    db_session.commit()
    after = rows(updraft)
    assert set(after) == {"managed_devops", TEMPLATED} and after["managed_devops"] == before["managed_devops"]
    row = after[TEMPLATED]
    assert updraft_row_problems(row) == [] and row["profile"]["match_criteria"]["updraft_lanes"] == []
    assert isinstance(row["default_billing_rate"], (int, float))


def test_updrafts_key_cannot_create_or_change_a_templated_offering(world):
    _owner, member, updraft, body = world
    assert updraft.post(f"{A}/offerings/import-sample", json=body).status_code == 403
    assert member.post(f"{A}/offerings/import-sample", json=body).status_code == 201
    edit = {"config": {}, "expected_revision": 1}
    assert updraft.put(f"{A}/offerings/{TEMPLATED}/commercial", json=edit).status_code == 403
