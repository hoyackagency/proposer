"""Per-bid contracts (phase 13, FB-33 and OD-3): a proposal holds an ordered list of any number of library contracts.

`proposal.msa_template` stays a mirror of the list (the first included MSA's file name, or "none"), so old clients, MCP
and Gov code keep working; proposals with no list stay on the legacy single-MSA path.
"""

from uuid import UUID, uuid4

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.models import Client, Proposal, ProposalContract
from app.services import file_store
from tests.settings_fixtures import ACME, GLOBEX, http, make_proposal, owner_client, person, signed_in  # noqa: F401

MSA = {"title": "Consulting Agreement", "kind": "msa",
       "body_markdown": "# Consulting Agreement\n\nA {{client_entity_type}} under {{mystery_field}}."}
NDA = {"title": "Mutual Non-Disclosure Agreement", "kind": "nda",
       "body_markdown": "# Mutual NDA\n\nA {{client_formation_jurisdiction}} party."}
DPA = {"title": "Data Processing Agreement", "kind": "dpa", "body_markdown": "# DPA\n\nProcessing terms."}


@pytest.fixture(autouse=True)
def _no_bucket(monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_bucket", "")


def _contract(client, spec, **changes) -> dict:
    response = client.post("/api/v1/contracts", json={**spec, **changes})
    assert response.status_code == 200, response.text
    return response.json()


def _refused_fields(response) -> set[str]:
    assert response.status_code == 422, response.text
    return {str(item["loc"][-1]) for item in response.json()["detail"]}


def _url(proposal) -> str:
    return f"/api/v1/proposals/{proposal.id}/contracts"


def _put(client, proposal, ids, **extra):
    return client.put(_url(proposal), json={"contract_ids": [str(item) for item in ids], **extra})


@pytest.fixture
def library(owner_client):
    return {name: _contract(owner_client, spec) for name, spec in (("msa", MSA), ("nda", NDA), ("dpa", DPA))}


@pytest.fixture
def proposal(db_session):
    return make_proposal(db_session, ACME)


# Task 1 ------------------------------------------------------------------------------------------------------------


def test_put_sets_an_ordered_list_and_mirrors_the_msa(owner_client, library, proposal, db_session):
    put = _put(owner_client, proposal, [library["msa"]["id"], library["nda"]["id"]])
    assert put.status_code == 200, put.text
    read = owner_client.get(_url(proposal))
    assert read.status_code == 200, read.text
    items = read.json()["items"]
    assert [item["contract_id"] for item in items] == [library["msa"]["id"], library["nda"]["id"]]
    first, second = items
    assert (first["title"], first["kind"], first["kind_label"], first["position"]) == (
        "Consulting Agreement", "msa", "Master services agreement (MSA)", 0)
    assert (second["title"], second["kind"], second["position"]) == ("Mutual Non-Disclosure Agreement", "nda", 1)
    for item in items:
        assert item["version"] == 1 and item["snapshot_version"] is None
        assert item["outdated"] is False and item["archived"] is False
    assert read.json()["legacy_msa_template"] is None
    db_session.expire_all()
    assert db_session.get(Proposal, proposal.id).msa_template == "Consulting Agreement.md"


def test_put_without_an_msa_mirrors_none_and_an_empty_list_removes_every_row(owner_client, library, proposal,
                                                                             db_session):
    assert _put(owner_client, proposal, [library["msa"]["id"]]).status_code == 200
    assert _put(owner_client, proposal, [library["nda"]["id"]]).status_code == 200
    db_session.expire_all()
    assert db_session.get(Proposal, proposal.id).msa_template == "none"
    assert [item["kind"] for item in owner_client.get(_url(proposal)).json()["items"]] == ["nda"]
    assert _put(owner_client, proposal, []).status_code == 200
    db_session.expire_all()
    assert db_session.get(Proposal, proposal.id).msa_template == "none"
    assert db_session.exec(select(ProposalContract).where(ProposalContract.proposal_id == proposal.id)).all() == []
    assert owner_client.get(_url(proposal)).json() == {"items": [], "legacy_msa_template": None}


def test_put_refuses_foreign_unknown_duplicate_too_many_and_newly_archived_ids(owner_client, signed_in, library,
                                                                                 proposal, db_session):
    other = signed_in(person("owner", GLOBEX))
    foreign = _contract(other, MSA)
    assert _refused_fields(_put(owner_client, proposal, [foreign["id"]])) == {"contract_ids"}
    assert _refused_fields(_put(owner_client, proposal, [uuid4()])) == {"contract_ids"}
    assert _refused_fields(_put(owner_client, proposal, [library["msa"]["id"]] * 2)) == {"contract_ids"}
    many = [_contract(owner_client, DPA, title=f"Extra {number}")["id"] for number in range(20)]
    assert _refused_fields(_put(owner_client, proposal, [library["msa"]["id"], *many])) == {"contract_ids"}
    assert _put(owner_client, proposal, many).status_code == 200                          # exactly 20 is allowed
    # Archived: refused when new to the list, kept when it is already on it.
    assert _put(owner_client, proposal, [library["nda"]["id"]]).status_code == 200
    assert owner_client.delete(f"/api/v1/contracts/{library['nda']['id']}").json()["status"] == "archived"
    assert _put(owner_client, proposal, [library["nda"]["id"], library["msa"]["id"]]).status_code == 200
    archived_dpa = _contract(owner_client, DPA, title="Old DPA")
    another = make_proposal(db_session, ACME)
    assert _put(owner_client, another, [archived_dpa["id"]]).status_code == 200
    assert owner_client.delete(f"/api/v1/contracts/{archived_dpa['id']}").json()["status"] == "archived"
    assert _refused_fields(_put(owner_client, proposal, [archived_dpa["id"]])) == {"contract_ids"}


def test_get_reports_missing_and_placeholder_fields_per_contract(owner_client, library, proposal):
    assert _put(owner_client, proposal, [library["msa"]["id"], library["nda"]["id"], library["dpa"]["id"]]).status_code == 200
    items = {item["kind"]: item for item in owner_client.get(_url(proposal)).json()["items"]}
    assert items["msa"]["missing"] == ["mystery_field"]
    assert items["msa"]["placeholders"] == ["client_entity_type"]
    assert items["nda"]["missing"] == [] and items["nda"]["placeholders"] == ["client_formation_jurisdiction"]
    assert items["dpa"]["missing"] == [] and items["dpa"]["placeholders"] == []
    # GET /msa-fields still answers for the first included MSA, from the library text.
    fields = owner_client.get(f"/api/v1/proposals/{proposal.id}/msa-fields").json()
    assert fields["template"] == "Consulting Agreement.md" and fields["missing"] == ["mystery_field"]


def test_put_keeps_snapshots_and_refresh_clears_them(owner_client, library, proposal, db_session):
    assert _put(owner_client, proposal, [library["msa"]["id"], library["nda"]["id"]]).status_code == 200
    for row in db_session.exec(select(ProposalContract).where(ProposalContract.proposal_id == proposal.id)).all():
        row.body_snapshot, row.version_snapshot = f"frozen {row.contract_id}", 1
        db_session.add(row)
    db_session.commit()
    owner_client.patch(f"/api/v1/contracts/{library['msa']['id']}", json={"body_markdown": "# New text"})
    read = owner_client.get(_url(proposal)).json()["items"]
    assert read[0]["snapshot_version"] == 1 and read[0]["version"] == 2 and read[0]["outdated"] is True
    reordered = _put(owner_client, proposal, [library["nda"]["id"], library["msa"]["id"]],
                     refresh=[library["msa"]["id"]])
    assert reordered.status_code == 200, reordered.text
    db_session.expire_all()
    rows = {str(row.contract_id): row for row in db_session.exec(
        select(ProposalContract).where(ProposalContract.proposal_id == proposal.id)).all()}
    nda, msa = rows[library["nda"]["id"]], rows[library["msa"]["id"]]
    assert (nda.position, nda.body_snapshot, nda.version_snapshot) == (0, f"frozen {nda.contract_id}", 1)
    assert (msa.position, msa.body_snapshot, msa.version_snapshot, msa.snapshot_at) == (1, None, None, None)


def test_a_viewer_cannot_change_a_bids_contracts_and_other_workspaces_cannot_see_them(owner_client, signed_in,
                                                                                         library, proposal):
    viewer = signed_in(person("viewer"))
    assert viewer.get(_url(proposal)).status_code == 200
    assert _put(viewer, proposal, [library["msa"]["id"]]).status_code == 403
    member = signed_in(person("member"))
    assert _put(member, proposal, [library["msa"]["id"]]).status_code == 200
    other = signed_in(person("owner", GLOBEX))
    assert other.get(_url(proposal)).status_code == 404
    assert _put(other, proposal, []).status_code == 404
