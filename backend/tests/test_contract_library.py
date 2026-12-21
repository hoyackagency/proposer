"""The contract library (phase 13, OD-3, FB-22): named contracts of five kinds, stored in the proposer database.

A contract has a human name of any wording and a kind; the server derives its file name once, from the name, and never
changes it, so a proposal's `msa_template` keeps naming it. Saving one never touches the storage bucket.
"""

import pytest

from app.core.config import get_settings
from app.services import file_store
from tests.settings_fixtures import ACME, GLOBEX, http, owner_client, person, signed_in  # noqa: F401

CONSULTING = {"title": "Consulting Agreement", "kind": "msa",
              "body_markdown": "# Consulting Agreement\n\n1. Services ..."}


@pytest.fixture(autouse=True)
def _no_bucket(monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_bucket", "")


def _refused_fields(response) -> set[str]:
    assert response.status_code == 422, response.text
    return {str(item["loc"][-1]) for item in response.json()["detail"]}


def _create(client, **changes):
    return client.post("/api/v1/contracts", json={**CONSULTING, **changes})


# Task 1 ------------------------------------------------------------------------------------------------------------


def test_an_owner_saves_a_named_contract_and_reads_it_back(owner_client):
    created = _create(owner_client)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["id"] and body["title"] == "Consulting Agreement"
    assert body["kind"] == "msa" and body["kind_label"] == "Master services agreement (MSA)"
    assert body["filename"] == "Consulting Agreement.md"
    assert body["version"] == 1 and body["include_by_default"] is False and body["archived"] is False
    assert body["characters"] == len(CONSULTING["body_markdown"])
    assert "body_markdown" not in body
    listed = owner_client.get("/api/v1/contracts").json()
    assert [item["id"] for item in listed] == [body["id"]]
    detail = owner_client.get(f"/api/v1/contracts/{body['id']}").json()
    assert detail["body_markdown"] == CONSULTING["body_markdown"]


def test_each_of_the_five_kinds_is_accepted_and_no_other(owner_client):
    labels = {}
    for number, kind in enumerate(("msa", "sow_terms", "nda", "terms", "dpa")):
        response = _create(owner_client, title=f"Contract {number}", kind=kind)
        assert response.status_code == 200, response.text
        labels[kind] = response.json()["kind_label"]
    assert labels == {"msa": "Master services agreement (MSA)", "sow_terms": "Statement of work terms",
                      "nda": "Non-disclosure agreement (NDA)", "terms": "Terms and conditions",
                      "dpa": "Data processing agreement (DPA)"}
    assert _refused_fields(_create(owner_client, title="Other", kind="other")) == {"kind"}


def test_body_size_bounds_and_empty_fields(owner_client):
    assert _create(owner_client, title="Six thousand", body_markdown="x" * 6_000).status_code == 200
    largest = _create(owner_client, title="Largest", body_markdown="y" * 300_000)
    assert largest.status_code == 200 and largest.json()["characters"] == 300_000
    assert _refused_fields(_create(owner_client, title="Too large", body_markdown="z" * 300_001)) == {"body_markdown"}
    assert _refused_fields(_create(owner_client, title="   ")) == {"title"}
    assert _refused_fields(_create(owner_client, title="Empty body", body_markdown="  \n ")) == {"body_markdown"}


def test_title_rules(owner_client):
    assert _create(owner_client).status_code == 200
    taken = _create(owner_client, title="consulting   agreement")
    assert _refused_fields(taken) == {"title"} and "taken" in taken.text
    for heading in ("Pricing", "Executive Summary", "table of contents"):
        assert _refused_fields(_create(owner_client, title=heading)) == {"title"}
    allowed = _create(owner_client, title="Master Services Agreement")
    assert allowed.status_code == 200 and allowed.json()["filename"] == "Master Services Agreement.md"


def test_titles_with_the_same_file_name_get_distinct_frozen_file_names(owner_client):
    first = _create(owner_client, title="Terms & Conditions").json()
    second = _create(owner_client, title="Terms Conditions").json()
    third = _create(owner_client, title="Terms (Conditions)").json()
    assert first["filename"] == "Terms Conditions.md"
    assert second["filename"] == "Terms Conditions 2.md"
    assert third["filename"] == "Terms Conditions 3.md"


def test_members_cannot_write_and_other_workspaces_cannot_see(signed_in, owner_client):
    created = _create(owner_client).json()
    member = signed_in(person("member"))
    assert _create(member, title="By a member").status_code == 403
    assert member.get("/api/v1/contracts").status_code == 200  # a member reads the library
    other = signed_in(person("owner", GLOBEX))
    assert other.get(f"/api/v1/contracts/{created['id']}").status_code == 404
    assert created["id"] not in [item["id"] for item in other.get("/api/v1/contracts").json()]
    # The same name is free in another workspace, under the same file name.
    assert _create(other).json()["filename"] == "Consulting Agreement.md"


def _refuse(*_args, **_kwargs):
    raise file_store.StorageError("bucket refused")


@pytest.fixture
def refusing_bucket(monkeypatch):
    for name in ("publish", "materialize", "stored", "pull_tree", "discard"):
        monkeypatch.setattr(file_store, name, _refuse)


def test_saving_a_contract_makes_no_bucket_call(owner_client, refusing_bucket):
    created = _create(owner_client, body_markdown="w" * 6_000)
    assert created.status_code == 200, created.text
    assert created.json()["characters"] == 6_000


# Task 2 ------------------------------------------------------------------------------------------------------------


def _detail(client, contract_id):
    return client.get(f"/api/v1/contracts/{contract_id}").json()


def test_edit_rename_kind_default_and_order(owner_client, refusing_bucket):
    created = _create(owner_client).json()
    url = f"/api/v1/contracts/{created['id']}"
    renamed = owner_client.patch(url, json={"title": "Advisory Agreement"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "Advisory Agreement" and renamed.json()["filename"] == "Consulting Agreement.md"
    assert renamed.json()["version"] == 1
    edited = owner_client.patch(url, json={"body_markdown": "# Advisory Agreement\n\nNew terms."}).json()
    assert edited["version"] == 2 and _detail(owner_client, created["id"])["body_markdown"].endswith("New terms.")
    unchanged = owner_client.patch(url, json={"body_markdown": "# Advisory Agreement\n\nNew terms."}).json()
    assert unchanged["version"] == 2
    moved = owner_client.patch(url, json={"kind": "nda", "include_by_default": True, "position": 7}).json()
    assert (moved["kind"], moved["kind_label"], moved["include_by_default"], moved["position"]) == (
        "nda", "Non-disclosure agreement (NDA)", True, 7)
    assert _refused_fields(owner_client.patch(url, json={"kind": "other"})) == {"kind"}
    assert _refused_fields(owner_client.patch(url, json={"body_markdown": "x" * 300_001})) == {"body_markdown"}
    second = _create(owner_client, title="Second").json()
    assert _refused_fields(owner_client.patch(f"/api/v1/contracts/{second['id']}",
                                              json={"title": "advisory agreement"})) == {"title"}
    assert owner_client.patch(url, json={"title": "ADVISORY agreement"}).status_code == 200  # its own name, recased
    assert [item["title"] for item in owner_client.get("/api/v1/contracts").json()] == ["Second", "ADVISORY agreement"]


def test_preview_fills_placeholders_from_the_workspace_and_a_client(owner_client, signed_in, db_session):
    from app.models import Client
    from tests.identity_fixtures import with_contract

    fields = owner_client.get("/api/v1/settings").json()["settings"]["contract"]["msa_field_defaults"]
    with_contract(db_session, ACME, msa_field_defaults={**fields, "governing_law_state": "Oregon"})
    created = _create(owner_client, body_markdown="Governed by the laws of {{governing_law_state}}.").json()
    preview = owner_client.get(f"/api/v1/contracts/{created['id']}/preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["content"] == "Governed by the laws of Oregon." and preview.json()["is_sample"] is True
    own = Client(company_name="Own Client", organization_id=ACME)
    theirs = Client(company_name="Their Client", organization_id=GLOBEX)
    db_session.add_all([own, theirs])
    db_session.commit()
    for_client = owner_client.get(f"/api/v1/contracts/{created['id']}/preview", params={"client_id": str(own.id)})
    assert for_client.json()["client"] == "Own Client" and for_client.json()["is_sample"] is False
    refused = owner_client.get(f"/api/v1/contracts/{created['id']}/preview", params={"client_id": str(theirs.id)})
    assert refused.status_code == 404


def test_delete_removes_an_unused_contract_and_archives_a_named_one(owner_client, db_session):
    from tests.identity_fixtures import with_contract
    from tests.settings_fixtures import make_proposal

    unused = _create(owner_client, title="Unused").json()
    deleted = owner_client.delete(f"/api/v1/contracts/{unused['id']}")
    assert deleted.json() == {"status": "deleted", "id": unused["id"], "references": 0}
    assert owner_client.get(f"/api/v1/contracts/{unused['id']}").status_code == 404

    named = _create(owner_client, include_by_default=True).json()
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = named["filename"]
    db_session.add(proposal)
    db_session.commit()
    with_contract(db_session, ACME, default_msa_template=named["filename"])
    archived = owner_client.delete(f"/api/v1/contracts/{named['id']}")
    assert archived.json() == {"status": "archived", "id": named["id"], "references": 2}
    kept = _detail(owner_client, named["id"])
    assert kept["archived"] is True and kept["include_by_default"] is False and kept["body_markdown"]
    assert owner_client.get("/api/v1/contracts").json() == []
    # The name is free again, under a new file name: the archived contract keeps its own.
    again = _create(owner_client).json()
    assert again["filename"] == "Consulting Agreement 2.md"


@pytest.fixture
def acme_files(tmp_path):
    from app.services.msa_template_service import template_directory

    directory = template_directory(ACME)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "MSA-2026.md").write_text("Intro line\n# Master Services Agreement\n\nTerms.\n", encoding="utf-8")
    (directory / "Consulting-Terms.md").write_text("No heading here.\n", encoding="utf-8")
    return directory


def test_existing_files_are_adopted_on_the_first_list(owner_client, acme_files):
    listed = owner_client.get("/api/v1/contracts").json()
    by_file = {item["filename"]: item for item in listed}
    assert set(by_file) == {"MSA-2026.md", "Consulting-Terms.md"}
    assert by_file["MSA-2026.md"]["title"] == "Master Services Agreement"
    assert by_file["Consulting-Terms.md"]["title"] == "Consulting Terms"
    assert {item["kind"] for item in listed} == {"msa"}
    assert by_file["MSA-2026.md"]["include_by_default"] is True             # the settings default (MSA-2026.md)
    assert by_file["Consulting-Terms.md"]["include_by_default"] is False
    assert by_file["MSA-2026.md"]["source_filename"] == "MSA-2026.md"
    assert _detail(owner_client, by_file["Consulting-Terms.md"]["id"])["body_markdown"] == "No heading here."
    (acme_files / "Later.md").write_text("# Later\n", encoding="utf-8")
    assert len(owner_client.get("/api/v1/contracts").json()) == 2             # adopted once only
    assert sorted(path.name for path in acme_files.iterdir()) == ["Consulting-Terms.md", "Later.md", "MSA-2026.md"]


def test_adoption_waits_for_the_bucket_and_retries(owner_client, acme_files, monkeypatch, caplog):
    pull_tree = file_store.pull_tree
    monkeypatch.setattr(file_store, "pull_tree", _refuse)
    with caplog.at_level("WARNING"):
        refused = owner_client.get("/api/v1/contracts")
    assert refused.status_code == 200 and refused.json() == []
    assert "contracts.adopt_failed" in caplog.text and "Terms." not in caplog.text
    monkeypatch.setattr(file_store, "pull_tree", pull_tree)
    assert len(owner_client.get("/api/v1/contracts").json()) == 2


def test_members_cannot_edit_or_delete(owner_client, signed_in):
    created = _create(owner_client).json()
    member = signed_in(person("member"))
    assert member.patch(f"/api/v1/contracts/{created['id']}", json={"title": "Mine"}).status_code == 403
    assert member.delete(f"/api/v1/contracts/{created['id']}").status_code == 403
    assert member.get(f"/api/v1/contracts/{created['id']}/preview").status_code == 200


def test_file_name_lookups(owner_client, db_session, acme_files, monkeypatch):
    from app.services import contract_library

    owner_client.get("/api/v1/contracts")                                    # adopts MSA-2026.md and Consulting-Terms.md
    created = _create(owner_client).json()
    archived = _create(owner_client, title="Old Terms").json()
    proposal_named = archived["filename"]
    from tests.settings_fixtures import make_proposal
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = proposal_named
    db_session.add(proposal)
    db_session.commit()
    assert owner_client.delete(f"/api/v1/contracts/{archived['id']}").json()["status"] == "archived"
    (acme_files / "File Only.md").write_text("# File only\n", encoding="utf-8")

    for name in ("publish", "materialize", "pull_tree", "discard"):
        monkeypatch.setattr(file_store, name, _refuse)
    calls = []
    monkeypatch.setattr(file_store, "stored", lambda path: calls.append(path) or False)
    db_session.expire_all()
    assert contract_library.text_for_filename(db_session, ACME, created["filename"]) == CONSULTING["body_markdown"]
    assert contract_library.text_for_filename(db_session, ACME, proposal_named) is not None  # archived included
    assert contract_library.text_for_filename(db_session, ACME, "Unknown.md") is None
    assert contract_library.text_for_filename(db_session, GLOBEX, created["filename"]) is None
    assert contract_library.contract_exists(db_session, ACME, created["filename"]) is True
    assert calls == []                                                       # a library name needs no bucket call
    assert contract_library.contract_exists(db_session, ACME, "File Only.md") is True
    assert contract_library.contract_exists(db_session, ACME, "Unknown.md") is False
    assert contract_library.contract_exists(db_session, GLOBEX, created["filename"]) is False
    assert contract_library.contract_exists(db_session, ACME, "none") is False
