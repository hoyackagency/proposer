"""A stored settings document written by a newer version of the app: this version opens it, changes it and keeps what it
does not know, and never shows that to anyone (17-16, section 6.1, item 10)."""

import logging
from copy import deepcopy

import pytest

from app.models import OrgSettingsRow, SettingsEvent
from app.schemas.company_profile import ExperienceEntry
from app.schemas.org_settings import GROUPS
from app.services import settings_store as store
from tests.settings_fixtures import (  # noqa: F401
    ACME, GLOBEX, OLIVE, http, make_proposal, owner_client, signed_in,
)

VALUE = "a-value-from-a-newer-version"  # every unknown value holds it, so one search shows a leak
TEMPLATE = {"key": "ws_security", "name": "Security", "methodology": "sfp",
            "documents": [{"kind": "risk_register", "title": "Risks", "owner": VALUE}], "audience": VALUE}
PROJECT = {"id": "ledger", "title": "Ledger", "client_type": "a bank", "summary": "Built it.", "case_study": VALUE}


def newer_document(session, organization_id=ACME) -> OrgSettingsRow:
    """The organization's row as a newer version left it: a group, keys inside groups at every depth, a check and a
    role this version does not have."""
    row = store.ensure_org_row(session, organization_id)
    data = deepcopy(row.settings)
    data["offers"] = {"rules": [VALUE]}
    data["commercial"]["discounts"] = {"early": VALUE}
    data["commercial"]["payment_terms"]["hourly"]["late_fee"] = VALUE
    data["internal_pricing"]["labor_cost_rates"] = {"senior": 90, "data_engineer": VALUE}
    data["identity"]["tagline"] = VALUE
    data["identity"]["signature"]["photo"] = VALUE
    data["identity"]["signature"]["phones"][0]["extension"] = VALUE
    data["writer"]["check_severities"] = {"future_check": VALUE}
    data["writer"]["past_performance"] = [PROJECT]
    data["visuals"]["motion"] = VALUE
    data["planning_templates"] = {"templates": [TEMPLATE], "shared": VALUE}
    row.settings = data
    session.add(row)
    session.commit()
    return row


def unknown_parts(settings: dict) -> dict:
    return {
        "offers": settings.get("offers"),
        "discounts": settings["commercial"].get("discounts"),
        "late_fee": settings["commercial"]["payment_terms"]["hourly"].get("late_fee"),
        "role": settings["internal_pricing"]["labor_cost_rates"].get("data_engineer"),
        "tagline": settings["identity"].get("tagline"),
        "photo": settings["identity"]["signature"].get("photo"),
        "extension": settings["identity"]["signature"]["phones"][0].get("extension"),
        "check": settings["writer"]["check_severities"].get("future_check"),
        "case_study": settings["writer"]["past_performance"][0].get("case_study"),
        "motion": settings["visuals"].get("motion"),
        "shared": settings["planning_templates"].get("shared"),
        "audience": settings["planning_templates"]["templates"][0].get("audience"),
        "document_owner": settings["planning_templates"]["templates"][0]["documents"][0].get("owner"),
    }


def test_a_newer_document_is_read_changed_by_the_save_route_and_still_whole(owner_client, db_session, caplog, monkeypatch):
    monkeypatch.setattr(store, "_reported", set())  # the names are logged once in a process
    before = unknown_parts(newer_document(db_session).settings)
    assert None not in before.values()

    read = owner_client.get("/api/v1/settings")
    assert read.status_code == 200 and VALUE not in read.text and "offers" not in read.json()["settings"]
    assert VALUE not in owner_client.get("/api/v1/company-profile").text

    caplog.set_level(logging.INFO)
    groups, version = read.json()["settings"], 1
    changes = {
        "commercial": {"validity_days": 45}, "internal_pricing": {"rate_floor": 60}, "identity": {"footer": "New"},
        "writer": {"facts": ["We answer in a day."]}, "document_defaults": {"include_charts": False},
        "visuals": {"style_prompt": "Plain paper."},
        "planning_templates": {"templates": [{**groups["planning_templates"]["templates"][0], "name": "Renamed"}]},
    }
    for group, change in changes.items():
        saved = owner_client.patch(f"/api/v1/settings/{group}", json={**groups[group], **change},
                                   headers={"If-Match": str(version)})
        version += 1
        assert saved.status_code == 200, saved.text
        assert saved.json()["version"] == version and VALUE not in saved.text
    # An empty visuals body is the reset; a whole company profile is the other public writer.
    assert owner_client.patch("/api/v1/settings/visuals", json={}, headers={"If-Match": str(version)}).status_code == 200
    profile = owner_client.get("/api/v1/company-profile").json() | {"prepared_by": "Acme Desk"}
    assert owner_client.put("/api/v1/company-profile", json=profile).status_code == 200

    db_session.expire_all()
    row = store.ensure_org_row(db_session, ACME)
    assert unknown_parts(row.settings) == before
    assert row.settings["commercial"]["validity_days"] == 45 and row.settings["identity"]["prepared_by"] == "Acme Desk"
    assert VALUE not in owner_client.get("/api/v1/settings/history").text
    assert "commercial.discounts" in caplog.text and "offers" in caplog.text and VALUE not in caplog.text


def test_the_save_route_still_refuses_what_it_does_not_know(owner_client, db_session):
    before = deepcopy(newer_document(db_session).settings)
    groups = owner_client.get("/api/v1/settings").json()["settings"]
    for group, extra in {"commercial": {"discounts": {}}, "identity": {"tagline": "x"},
                         "writer": {"check_severities": {"future_check": "off"}}}.items():
        refused = owner_client.patch(f"/api/v1/settings/{group}", json={**groups[group], **extra}, headers={"If-Match": "1"})
        assert refused.status_code == 422 and VALUE not in refused.text
    assert owner_client.patch("/api/v1/settings/offers", json={}, headers={"If-Match": "1"}).status_code == 404
    stale = owner_client.patch("/api/v1/settings/commercial", json=groups["commercial"], headers={"If-Match": "9"})
    assert stale.status_code == 409 and VALUE not in stale.text  # the conflict carries the current document
    db_session.expire_all()
    assert store.ensure_org_row(db_session, ACME).settings == before


def test_an_entry_of_a_list_keeps_its_unknown_keys_and_takes_them_with_it_when_removed(db_session):
    newer_document(db_session)
    other = ExperienceEntry(id="portal", title="Portal", client_type="a clinic", summary="Built it.")

    def projects(change):
        row = store.merge_group(db_session, ACME, "writer", lambda old: {"past_performance": change(old.past_performance)},
                                actor=OLIVE)
        return [(item["id"], item["title"], item.get("case_study")) for item in row.settings["writer"]["past_performance"]]

    renamed = lambda old: [other.model_dump(), {**old[0].model_dump(), "title": "Ledger 2"}]  # noqa: E731
    assert projects(renamed) == [("portal", "Portal", None), ("ledger", "Ledger 2", VALUE)]
    assert projects(lambda old: [old[0].model_dump()]) == [("portal", "Portal", None)]

    # A phone has no id: the same phone keeps its keys wherever it stands, and one edited in place keeps them too.
    first, second = store.get_org_settings(db_session, ACME).identity.signature.phones
    for phones in ([second, first], [second, first.model_copy(update={"label": "Mobile"})]):
        row = store.merge_group(db_session, ACME, "identity", lambda old: {  # noqa: B023
            "signature": {"phones": [phone.model_dump() for phone in phones]}}, actor=OLIVE)
        assert [phone.get("extension") for phone in row.settings["identity"]["signature"]["phones"]] == [None, VALUE]


def test_the_position_of_a_phone_says_nothing_once_the_list_is_shorter_or_longer(db_session):
    """The first phone is removed and the second one edited in one save: the extension went with the first."""
    newer_document(db_session)
    _, second = store.get_org_settings(db_session, ACME).identity.signature.phones
    row = store.merge_group(db_session, ACME, "identity", lambda _: {
        "signature": {"phones": [{**second.model_dump(), "label": "Mobile"}]}}, actor=OLIVE)
    assert row.settings["identity"]["signature"]["phones"] == [{**second.model_dump(), "label": "Mobile"}]


def test_no_labor_rate_this_version_knows_leaves_the_roles_it_does_not_know(owner_client, db_session):
    """The pricing card sends null for the rates when none of the roles it shows has one."""
    row = newer_document(db_session)

    def save(change: dict) -> dict:
        read = owner_client.get("/api/v1/settings").json()
        saved = owner_client.patch("/api/v1/settings/internal_pricing", headers={"If-Match": str(read["version"])},
                                   json={**read["settings"]["internal_pricing"], **change})
        assert saved.status_code == 200 and VALUE not in saved.text, saved.text
        db_session.expire_all()
        assert row.settings["internal_pricing"]["labor_cost_rates"]["data_engineer"] == VALUE
        return row.settings["internal_pricing"]

    assert save({"labor_cost_rates": None})["labor_cost_rates"] == {"data_engineer": VALUE}  # the last known rate is cleared
    # Nothing this version knows is what a workspace with no rates reads, so the card's null is then no change.
    assert owner_client.get("/api/v1/settings").json()["settings"]["internal_pricing"]["labor_cost_rates"] is None
    assert save({"labor_cost_rates": None, "rate_floor": 61})["rate_floor"] == 61
    latest = owner_client.get("/api/v1/settings/history").json()[0]
    assert [change["field"] for change in latest["changes"]] == ["internal_pricing.rate_floor"]
    assert save({"labor_cost_rates": {"senior": 95}})["labor_cost_rates"] == {"senior": 95, "data_engineer": VALUE}


def test_the_event_of_a_removal_holds_what_went_with_it_and_the_api_does_not_show_it(owner_client, db_session):
    newer_document(db_session)
    read = owner_client.get("/api/v1/settings").json()["settings"]
    store.write_group(db_session, ACME, "identity", GROUPS["identity"].model_validate({**read["identity"], "signature": None}),
                      expected_version=None, actor=OLIVE)
    store.write_group(db_session, ACME, "writer", GROUPS["writer"].model_validate({**read["writer"], "past_performance": []}),
                      expected_version=None, actor=OLIVE)

    def old(event, field):
        return next(change["old"] for change in event.changes if change["field"] == field)

    writer, identity = store.history(db_session, ACME, 2)
    signature = old(identity, "identity.signature")
    assert signature["photo"] == signature["phones"][0]["extension"] == VALUE
    assert old(writer, "writer.past_performance") == [{**read["writer"]["past_performance"][0], "case_study": VALUE}]
    shown = owner_client.get("/api/v1/settings/history")
    assert VALUE not in shown.text
    assert {change["field"]: change["old"] for change in shown.json()[1]["changes"]}["identity.signature"] \
        == read["identity"]["signature"]


def test_recent_changes_reach_past_the_events_this_version_cannot_show(owner_client, db_session):
    store.ensure_org_row(db_session, ACME)
    for version in range(2, 120):
        group, name = ("commercial", "validity_days") if version in (3, 4) else ("offers", "rules")
        db_session.add(SettingsEvent(organization_id=ACME, version=version, actor_id="x", actor_name="X", settings_group=group,
                                     changes=[{"field": f"{group}.{name}", "old": None, "new": version}]))
    db_session.commit()

    def versions(limit):
        return [event["version"] for event in owner_client.get(f"/api/v1/settings/history?limit={limit}").json()]

    assert versions(50) == [4, 3, 1] and versions(2) == [4, 3] and versions(1) == [4]


def test_history_leaves_out_what_a_newer_version_recorded(owner_client, db_session):
    store.ensure_org_row(db_session, ACME)
    hourly = {"advance_percent": 20, "net_days": None}
    terms = {"fixed_price": {"deposit_percent": 20, "net_days": 30}, "subscription": {"net_days": 15}}
    recorded = {
        2: ("offers", [{"field": "offers.rules", "old": None, "new": [VALUE]}]),
        3: ("commercial", [{"field": "commercial.discounts", "old": None, "new": VALUE},
                           {"field": "commercial.validity_days", "old": None, "new": 30}]),
        4: ("commercial", [{"field": "commercial.payment_terms", "old": {**terms, "hourly": hourly},
                            "new": {**terms, "hourly": {**hourly, "late_fee": VALUE}}}]),
        5: ("commercial", [{"field": "commercial.payment_terms", "old": {**terms, "hourly": hourly},
                            "new": {**terms, "hourly": {"advance_percent": 30, "net_days": 10, "late_fee": VALUE}}}]),
        # Recorded by an older version, of a field this one retired: still history an owner may read.
        6: ("commercial", [{"field": "commercial.default_payment_terms", "old": {"type": "net"}, "new": None}]),
    }
    for version, (group, changes) in recorded.items():
        db_session.add(SettingsEvent(organization_id=ACME, version=version, actor_id="x", actor_name="X",
                                     settings_group=group, changes=changes))
    db_session.commit()

    shown = owner_client.get("/api/v1/settings/history")
    assert shown.status_code == 200 and VALUE not in shown.text
    events = {event["version"]: event["changes"] for event in shown.json()}
    assert sorted(events) == [1, 3, 5, 6]  # 2 and 4 changed only what this version does not know
    assert events[3] == [{"field": "commercial.validity_days", "old": None, "new": 30}]
    # What an undo sends back is what the strict save route takes.
    assert events[5][0]["new"] == {**terms, "hourly": {"advance_percent": 30, "net_days": 10}}
    assert events[6] == recorded[6][1]


def test_a_defaults_snapshot_of_a_newer_version_opens_and_its_proposal_shows_none_of_it(owner_client, db_session):
    from app.services import defaults_snapshot

    proposal = make_proposal(db_session, ACME)
    defaults_snapshot.stamp_new_proposal(db_session, proposal)
    known = deepcopy(proposal.defaults_snapshot)
    newer = {**deepcopy(known), "discounts": VALUE}
    newer["quote_terms"]["price_lock"] = VALUE
    newer["shows"]["later"] = VALUE
    proposal.defaults_snapshot = newer
    db_session.add(proposal)
    db_session.commit()

    assert proposal.defaults.model_dump(mode="json") == known
    assert owner_client.get(f"/api/v1/proposals/{proposal.id}/settings-drift").status_code == 200
    detail = owner_client.get(f"/api/v1/proposals/{proposal.id}")
    # What the proposal shows is its own choice, not a default: it has a route of its own.
    defaults = {key: value for key, value in known.items() if key != "shows"}
    assert detail.status_code == 200 and VALUE not in detail.text and detail.json()["defaults_snapshot"] == defaults
    # A redraft that fails puts the newer version's snapshot back as it was.
    previous = defaults_snapshot.refresh_for_redraft(db_session, proposal.id)
    defaults_snapshot.restore_snapshot(db_session, proposal.id, previous)
    assert proposal.defaults_snapshot == newer


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_redraft_takes_todays_defaults_and_keeps_the_rest_of_the_snapshot(db_session, status):
    from app.models import AgentRun, Proposal
    from app.services import defaults_snapshot, write_jobs

    def writer(session, proposal_id, request, **kwargs):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        session.add(run)
        session.commit()
        return run

    proposal = make_proposal(db_session, ACME)
    defaults_snapshot.stamp_new_proposal(db_session, proposal)
    # The proposal's own choice of graphs (17-15). Without it the proposal reads as an old one.
    newer = {**deepcopy(proposal.defaults_snapshot), "shows": {"v": 1, "graphs": [VALUE]}}
    newer["quote_terms"]["price_lock"] = VALUE
    newer["shows"]["later"] = VALUE
    proposal.defaults_snapshot = newer
    db_session.add(proposal)
    db_session.commit()
    store.merge_group(db_session, ACME, "commercial", lambda _: {"quote_defaults": {"term_months": 24}}, actor=OLIVE)

    write_jobs.call_writer(db_session, proposal.id, write_jobs.Prepared(None, None), writer=writer)
    db_session.expire_all()
    stored = db_session.get(Proposal, proposal.id)
    if status == "failed":
        assert stored.defaults_snapshot == newer
        return
    today = defaults_snapshot.current_defaults(db_session, ACME)
    assert stored.defaults.model_copy(update={"shows": None}) == today and today.quote_terms.term_months == 24 != newer["quote_terms"]["term_months"]
    assert stored.defaults_snapshot["shows"] == newer["shows"]
    assert stored.defaults_snapshot["quote_terms"]["price_lock"] == VALUE


def test_a_new_row_never_inherits_what_this_version_cannot_judge(db_session):
    """An internal organization's first row copies the null row's known settings. Workspace-made content is left out of
    that copy (planning templates), and an unknown group may be just that."""
    newer_document(db_session, None)
    row = store.ensure_org_row(db_session, GLOBEX)
    assert VALUE not in str(row.settings) and "offers" in store.ensure_org_row(db_session, None).settings
