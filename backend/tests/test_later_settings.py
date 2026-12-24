"""Settings a later release writes, read by this one first (17-14 section 11.1, 17-15 section 7): the workspace's ways to
estimate, the workspace's list of graphs, and what one proposal shows. Nothing here changes what the app does today: a
document that does not use them is stored without them, so the version before this one still reads it."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.models import AgentRun, Proposal
from app.schemas.defaults_snapshot import DefaultsSnapshot
from app.schemas.org_settings import DocumentDefaults, EstimationSettings, from_profile, to_profile
from app.services import defaults_snapshot, write_jobs
from app.services import settings_store as store
from tests.settings_fixtures import ACME, GLOBEX, OLIVE, http, make_proposal, owner_client, signed_in  # noqa: F401

NEWER = "a-value-from-a-newer-version"
METHOD = {"key": "ws_pages", "name": "Pages", "lines": [{"key": "page", "hours": NEWER}], "v": 3}
ESTIMATION = {"methods": [METHOD], "default": "ws_pages", "finished_jobs": [{"name": NEWER, "hours": 40}]}
SHOWS = {"v": 1, "drawings": "new", "graphs": ["cone", "payments"], "cover": {"look": "Quiet paper"}}
URL = "/api/v1/settings/document_defaults"


def saved_row(session, organization_id=ACME, **groups):
    """The organization's row with `groups` laid over it, as a later release stored them."""
    row = store.ensure_org_row(session, organization_id)
    data = deepcopy(row.settings)
    for group, values in groups.items():
        data[group] = {**data.get(group, {}), **deepcopy(values)}
    row.settings = data
    session.add(row)
    session.commit()
    return row


def patch_defaults(client, *, drop=(), **change):
    read = client.get("/api/v1/settings").json()
    body = {key: value for key, value in read["settings"]["document_defaults"].items() if key not in drop}
    return client.patch(URL, json={**body, **change}, headers={"If-Match": str(read["version"])})


# The version before this one


def test_a_document_that_does_not_use_them_is_stored_without_them(owner_client, db_session):
    row = store.ensure_org_row(db_session, ACME)
    assert "estimation" not in row.settings and "graphs" not in row.settings["document_defaults"]
    assert patch_defaults(owner_client, include_charts=False).status_code == 200
    db_session.expire_all()
    assert "estimation" not in row.settings and "graphs" not in row.settings["document_defaults"]
    assert "estimation" not in store.ensure_null_row(db_session).settings


def test_a_new_proposal_is_stamped_with_what_it_shows_and_the_defaults_are_not(db_session):
    proposal = make_proposal(db_session, ACME)
    defaults_snapshot.stamp_new_proposal(db_session, proposal)
    assert proposal.defaults_snapshot["shows"] == defaults_snapshot.starting_shows(db_session, ACME)
    assert "shows" not in defaults_snapshot.current_defaults(db_session, ACME).model_dump(mode="json")


# Ways to estimate


def test_the_ways_to_estimate_are_read_and_no_write_changes_them(owner_client, db_session):
    assert store.get_org_settings(db_session, ACME).estimation == EstimationSettings()
    row = saved_row(db_session, estimation=ESTIMATION)
    read = store.get_org_settings(db_session, ACME).estimation
    assert (read.default, [(method.key, method.name) for method in read.methods]) == ("ws_pages", [("ws_pages", "Pages")])

    assert patch_defaults(owner_client, include_glance=False).status_code == 200
    profile = owner_client.get("/api/v1/company-profile").json() | {"prepared_by": "Acme Desk"}
    assert owner_client.put("/api/v1/company-profile", json=profile).status_code == 200
    store.merge_group(db_session, ACME, "writer", lambda _: {"facts": ["We answer in a day."]}, actor=OLIVE)
    db_session.expire_all()
    assert row.version == 4 and row.settings["estimation"] == ESTIMATION


def test_what_this_release_does_not_read_in_the_group_survives_even_when_the_rest_is_empty(db_session):
    row = saved_row(db_session, estimation={"finished_jobs": ESTIMATION["finished_jobs"]})
    store.merge_group(db_session, ACME, "writer", lambda _: {"facts": ["We answer in a day."]}, actor=OLIVE)
    assert row.settings["estimation"] == {"finished_jobs": ESTIMATION["finished_jobs"]}


def test_only_typing_the_prices_can_be_chosen_and_the_rest_stays_as_it_is(owner_client, db_session):
    saved_row(db_session, estimation=ESTIMATION)
    refused = owner_client.patch("/api/v1/settings/estimation", json={"methods": []}, headers={"If-Match": "1"})
    assert refused.status_code == 422
    read = owner_client.get("/api/v1/settings")
    assert read.json()["settings"]["estimation"] == {"default": None} and NEWER not in read.text

    saved = owner_client.patch("/api/v1/settings/estimation", json={"default": "typed"}, headers={"If-Match": "1"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["estimation"] == {"default": "typed"}
    db_session.expire_all()
    assert store.ensure_org_row(db_session, ACME).settings["estimation"] == {**ESTIMATION, "default": "typed"}

    cleared = owner_client.patch("/api/v1/settings/estimation", json={"default": None}, headers={"If-Match": "2"})
    assert cleared.json()["settings"]["estimation"] == {"default": None}
    db_session.expire_all()
    left = store.ensure_org_row(db_session, ACME).settings["estimation"]
    assert left.pop("default", None) is None and left == {k: v for k, v in ESTIMATION.items() if k != "default"}


def test_a_new_workspace_never_takes_over_the_installations_ways_to_estimate(db_session):
    saved_row(db_session, None, estimation=ESTIMATION)
    assert store.get_org_settings(db_session, None).estimation.default == "ws_pages"
    assert "estimation" not in store.ensure_org_row(db_session, GLOBEX).settings


def test_a_profile_write_carries_the_ways_to_estimate():
    base = store.DEFAULT_SETTINGS.model_copy(update={"estimation": EstimationSettings(default="ws_pages")})
    assert from_profile(to_profile(base), base.commercial, base=base).estimation.default == "ws_pages"


# The workspace's list of graphs


def test_an_older_browser_tab_keeps_the_list_of_graphs(owner_client, db_session):
    row = saved_row(db_session, document_defaults={"graphs": ["cone", "timeline"]})
    saved = patch_defaults(owner_client, drop=("graphs",), include_glance=False)
    assert saved.status_code == 200, saved.text
    db_session.expire_all()
    assert row.settings["document_defaults"]["graphs"] == ["cone", "timeline"]
    assert row.settings["document_defaults"]["include_glance"] is False


def test_a_graph_this_version_does_not_know_is_ignored_when_reading_and_kept(owner_client, db_session):
    row = saved_row(db_session, document_defaults={"graphs": [NEWER, "cone"]})
    assert store.get_org_settings(db_session, ACME).document_defaults.graphs == ["cone"]
    assert NEWER not in owner_client.get("/api/v1/settings").text
    # The list goes back as it was read: that is no change, and nothing is lost.
    assert patch_defaults(owner_client, include_glance=False).status_code == 200
    db_session.expire_all()
    assert row.settings["document_defaults"]["graphs"] == [NEWER, "cone"]
    assert patch_defaults(owner_client, graphs=["payments"]).status_code == 200
    db_session.expire_all()
    assert sorted(row.settings["document_defaults"]["graphs"]) == [NEWER, "payments"]
    assert NEWER not in owner_client.get("/api/v1/settings/history").text


def test_a_graph_this_version_does_not_know_is_refused_when_saving(owner_client, db_session):
    refused = patch_defaults(owner_client, graphs=["cone", "pie"])
    assert refused.status_code == 422
    assert "graphs" not in store.ensure_org_row(db_session, ACME).settings["document_defaults"]
    with pytest.raises(ValidationError):
        DocumentDefaults.model_validate({**store.DEFAULT_SETTINGS.document_defaults.model_dump(), "graphs": ["pie"]})


def test_the_list_is_cleared_only_on_purpose(owner_client, db_session):
    row = saved_row(db_session, document_defaults={"graphs": ["cone"]})
    assert patch_defaults(owner_client, graphs=[]).json()["settings"]["document_defaults"]["graphs"] == []
    db_session.expire_all()
    assert row.settings["document_defaults"]["graphs"] == []  # no graph at all, which is not "never chosen"
    assert patch_defaults(owner_client, graphs=None).status_code == 200
    db_session.expire_all()
    assert "graphs" not in row.settings["document_defaults"]


# What one proposal shows


def showing(session, shows) -> Proposal:
    proposal = make_proposal(session, ACME)
    defaults_snapshot.stamp_new_proposal(session, proposal)
    proposal.defaults_snapshot = {**proposal.defaults_snapshot, "shows": deepcopy(shows)}
    session.add(proposal)
    session.commit()
    return proposal


def test_what_a_proposal_shows_is_read_and_is_no_setting_of_the_workspace(owner_client, db_session):
    proposal = showing(db_session, SHOWS)
    shows = proposal.defaults.shows
    assert (shows.drawings, shows.graphs, shows.cover.look) == ("new", ["cone", "payments"], "Quiet paper")
    detail = owner_client.get(f"/api/v1/proposals/{proposal.id}")
    assert detail.status_code == 200 and "shows" not in detail.json()["defaults_snapshot"]
    assert "Quiet paper" not in detail.text
    db_session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="completed"))
    db_session.commit()
    drift = owner_client.get(f"/api/v1/proposals/{proposal.id}/settings-drift")
    assert drift.status_code == 200 and drift.json()["fields"] == []


@pytest.mark.parametrize("stored", [
    {"v": 2, "drawings": "newest", "graphs": ["cone", NEWER], "cover": {"look": "x", "size": NEWER}, "extra": NEWER},
    {},
])
def test_a_later_shape_never_makes_the_payment_terms_unreadable(owner_client, db_session, stored):
    proposal = showing(db_session, stored)
    assert proposal.defaults.quote_terms is not None and proposal.defaults.shows is not None
    assert proposal.defaults.shows.graphs == (["cone"] if stored else None)
    assert NEWER not in owner_client.get(f"/api/v1/proposals/{proposal.id}").text


def rewrite(session, proposal, status, meanwhile=None):
    """A rewrite that ends in `status`; `meanwhile` is what a person's own change stores while it runs."""
    def writer(own, proposal_id, request, **kwargs):
        if meanwhile is not None:
            live = own.get(Proposal, proposal_id)
            live.defaults_snapshot = meanwhile(dict(live.defaults_snapshot))
            own.add(live)
            own.commit()
        if status == "raises":
            raise RuntimeError("the model went away")
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        own.add(run)
        own.commit()
        return run

    if status == "raises":
        with pytest.raises(RuntimeError):
            write_jobs.call_writer(session, proposal.id, write_jobs.Prepared(None, None), writer=writer)
    else:
        write_jobs.call_writer(session, proposal.id, write_jobs.Prepared(None, None), writer=writer)
    session.expire_all()
    return session.get(Proposal, proposal.id).defaults_snapshot


@pytest.mark.parametrize("status", ["completed", "failed", "raises"])
def test_a_rewrite_keeps_what_the_proposal_shows_and_what_was_chosen_while_it_ran(db_session, status):
    stored = {**SHOWS, "graphs": ["cone", NEWER], "extra": NEWER}
    assert rewrite(db_session, showing(db_session, stored), status)["shows"] == stored
    chosen = {**SHOWS, "graphs": ["timeline"]}
    proposal = showing(db_session, stored)
    assert rewrite(db_session, proposal, status, lambda snapshot: {**snapshot, "shows": chosen})["shows"] == chosen


@pytest.mark.parametrize("status", ["completed", "failed", "raises"])
def test_a_rewrite_of_an_older_proposal_does_not_give_it_a_list(db_session, status):
    proposal = make_proposal(db_session, ACME)
    defaults_snapshot.stamp_new_proposal(db_session, proposal)
    proposal.defaults_snapshot = {key: value for key, value in proposal.defaults_snapshot.items() if key != "shows"}
    db_session.add(proposal)
    db_session.commit()
    saved_row(db_session, document_defaults={"graphs": ["cone"]})
    assert "shows" not in rewrite(db_session, proposal, status)


def test_a_failed_rewrite_still_puts_the_old_terms_back(db_session):
    proposal = showing(db_session, SHOWS)
    before = deepcopy(proposal.defaults_snapshot)
    store.merge_group(db_session, ACME, "commercial", lambda _: {"quote_defaults": {"term_months": 24}}, actor=OLIVE)
    assert rewrite(db_session, proposal, "failed") == before
    assert rewrite(db_session, proposal, "completed")["quote_terms"]["term_months"] == 24


def test_the_part_is_left_out_of_a_snapshot_that_has_none(db_session):
    known = defaults_snapshot.current_defaults(db_session, ACME)
    assert "shows" not in known.model_dump() and "shows" not in known.model_dump_json()
    assert DefaultsSnapshot.model_validate(known.model_dump(mode="json")) == known
