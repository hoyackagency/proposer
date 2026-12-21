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
