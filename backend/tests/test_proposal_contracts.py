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
from tests.settings_fixtures import (  # noqa: F401
    ACME,
    GLOBEX,
    http,
    make_proposal,
    owner_client,
    person,
    signed_in,
)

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


# Task 2 ------------------------------------------------------------------------------------------------------------


def _client_id(session, organization_id=ACME) -> str:
    client = Client(company_name="Acme", organization_id=organization_id)
    session.add(client)
    session.commit()
    return str(client.id)


def _create_proposal(client, client_id, **extra):
    return client.post("/api/v1/proposals", json={"client_id": client_id, "title": "Bid", **extra})


def _listed(session, proposal_id) -> list[str]:
    session.expire_all()
    return [str(row.contract_id) for row in session.exec(
        select(ProposalContract).where(ProposalContract.proposal_id == UUID(str(proposal_id)))
        .order_by(ProposalContract.position)).all()]


@pytest.fixture
def defaults(owner_client):
    """MSA (included on new proposals, first), NDA (included, second) and DPA (not included)."""
    return {"msa": _contract(owner_client, MSA, include_by_default=True, position=0),
            "nda": _contract(owner_client, NDA, include_by_default=True, position=1),
            "dpa": _contract(owner_client, DPA, position=2)}


def _offering(client, key, **extra):
    response = client.post("/api/v1/offerings", json={"name": key.title(), "profile": {"key": key}, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def test_a_new_proposal_takes_the_workspaces_included_contracts_in_library_order(owner_client, defaults, db_session):
    created = _create_proposal(owner_client, _client_id(db_session))
    assert created.status_code == 200, created.text
    assert _listed(db_session, created.json()["id"]) == [defaults["msa"]["id"], defaults["nda"]["id"]]
    assert created.json()["msa_template"] == "Consulting Agreement.md"


def test_an_offerings_default_contracts_win_over_the_workspace(owner_client, defaults, db_session):
    client_id = _client_id(db_session)
    _offering(owner_client, "privacy", default_contract_ids=[defaults["dpa"]["id"]])
    _offering(owner_client, "follows")
    _offering(owner_client, "bare", default_contract_ids=[])
    privacy = _create_proposal(owner_client, client_id, offering_key="privacy")
    assert privacy.status_code == 200, privacy.text
    assert _listed(db_session, privacy.json()["id"]) == [defaults["dpa"]["id"]]
    assert db_session.get(Proposal, UUID(privacy.json()["id"])).msa_template == "none"
    follows = _create_proposal(owner_client, client_id, offering_key="follows").json()
    assert _listed(db_session, follows["id"]) == [defaults["msa"]["id"], defaults["nda"]["id"]]
    bare = _create_proposal(owner_client, client_id, offering_key="bare").json()
    assert _listed(db_session, bare["id"]) == []
    assert db_session.get(Proposal, UUID(bare["id"])).msa_template == "none"


def test_explicit_contract_ids_then_an_explicit_msa_template_win(owner_client, defaults, db_session):
    client_id = _client_id(db_session)
    _offering(owner_client, "privacy", default_contract_ids=[defaults["dpa"]["id"]])
    chosen = _create_proposal(owner_client, client_id, offering_key="privacy", contract_ids=[defaults["nda"]["id"]])
    assert chosen.status_code == 200, chosen.text
    assert _listed(db_session, chosen.json()["id"]) == [defaults["nda"]["id"]]
    assert chosen.json()["msa_template"] == "none"
    named = _create_proposal(owner_client, client_id, msa_template="Consulting Agreement.md").json()
    assert _listed(db_session, named["id"]) == [defaults["msa"]["id"]]
    assert named["msa_template"] == "Consulting Agreement.md"
    none = _create_proposal(owner_client, client_id, msa_template="none").json()
    assert _listed(db_session, none["id"]) == [] and none["msa_template"] == "none"
    refused = _create_proposal(owner_client, client_id, contract_ids=[str(uuid4())])
    assert _refused_fields(refused) == {"contract_ids"}


def _legacy_file(tmp_path, monkeypatch, name="MSA-2024.md", text="Terms of the legacy MSA"):
    from app.services import msa_template_service as templates

    monkeypatch.setattr(templates, "DOCS_DIR", tmp_path / "legacy")
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(tmp_path / "exports"))
    templates.save_msa_template(name, text, ACME)


def _default_msa(session, filename):
    from tests.identity_fixtures import with_contract

    with_contract(session, ACME, default_msa_template=filename)


def test_a_workspace_without_a_library_keeps_its_single_default_msa(owner_client, db_session, tmp_path, monkeypatch):
    from app.services.proposal_contracts import included_contracts

    _legacy_file(tmp_path, monkeypatch)
    _default_msa(db_session, "MSA-2024.md")
    created = _create_proposal(owner_client, _client_id(db_session))
    assert created.status_code == 200, created.text
    assert created.json()["msa_template"] == "MSA-2024.md" and _listed(db_session, created.json()["id"]) == []
    entries = included_contracts(db_session, db_session.get(Proposal, UUID(created.json()["id"])))
    assert [(entry.legacy, entry.title, entry.body) for entry in entries] == [
        (True, "Master Services Agreement", "Terms of the legacy MSA")]


def test_a_library_with_nothing_included_by_default_gives_no_contracts(owner_client, db_session):
    _contract(owner_client, MSA)
    created = _create_proposal(owner_client, _client_id(db_session))
    assert created.status_code == 200, created.text
    assert created.json()["msa_template"] == "none" and _listed(db_session, created.json()["id"]) == []


def test_import_and_the_sales_handoff_seed_the_same_way_and_private_drafts_get_none(owner_client, signed_in, defaults,
                                                                                      db_session):
    from app.services import sales_funnel
    from tests.settings_fixtures import bound_key
    from tests.test_sales_funnel import brief

    client_id = _client_id(db_session)
    imported = owner_client.post("/api/v1/proposals/import", json={"client_id": client_id, "report": {"sections": {}}})
    assert imported.status_code == 200, imported.text
    assert _listed(db_session, imported.json()["id"]) == [defaults["msa"]["id"], defaults["nda"]["id"]]
    assert imported.json()["msa_template"] == "Consulting Agreement.md"

    offering = _offering(owner_client, "privacy", default_contract_ids=[defaults["dpa"]["id"]])
    raw = brief(organization_id=ACME, source_id=uuid4(), offering_id=offering["id"])
    handoff = sales_funnel.receive(db_session, raw, f"key-{uuid4()}", sales_funnel.parse_brief(raw))
    assert _listed(db_session, handoff.proposal_id) == [defaults["dpa"]["id"]]
    assert db_session.get(Proposal, handoff.proposal_id).msa_template == "none"
    plain = brief(organization_id=ACME, source_id=uuid4())
    handoff = sales_funnel.receive(db_session, plain, f"key-{uuid4()}", sales_funnel.parse_brief(plain))
    assert _listed(db_session, handoff.proposal_id) == [defaults["msa"]["id"], defaults["nda"]["id"]]

    private = signed_in(bound_key("member"), membership_role="member")
    draft = _create_proposal(private, _private_client(private))
    assert draft.status_code == 200, draft.text
    assert draft.json()["msa_template"] == "none" and _listed(db_session, draft.json()["id"]) == []
    refused = private.patch(f"/api/v1/proposals/{draft.json()['id']}", json={"contract_ids": [defaults["nda"]["id"]]})
    assert refused.status_code == 422


def _private_client(client) -> str:
    created = client.post("/api/v1/clients", json={"company_name": "Private prospect"})
    assert created.status_code == 200, created.text
    return created.json()["id"]


def test_patch_contract_ids_replaces_the_list_and_a_legacy_msa_template_maps_onto_it(owner_client, defaults,
                                                                                       db_session):
    second = _contract(owner_client, MSA, title="Second MSA")
    proposal = _create_proposal(owner_client, _client_id(db_session)).json()
    url = f"/api/v1/proposals/{proposal['id']}"
    ids = [defaults["nda"]["id"], defaults["msa"]["id"], defaults["dpa"]["id"]]
    patched = owner_client.patch(url, json={"contract_ids": ids})
    assert patched.status_code == 200, patched.text
    assert _listed(db_session, proposal["id"]) == ids and patched.json()["msa_template"] == "Consulting Agreement.md"
    swapped = owner_client.patch(url, json={"msa_template": "Second MSA.md"})
    assert swapped.status_code == 200, swapped.text
    assert _listed(db_session, proposal["id"]) == [defaults["nda"]["id"], second["id"], defaults["dpa"]["id"]]
    assert swapped.json()["msa_template"] == "Second MSA.md"
    removed = owner_client.patch(url, json={"msa_template": "none"}).json()
    assert _listed(db_session, proposal["id"]) == [defaults["nda"]["id"], defaults["dpa"]["id"]]
    assert removed["msa_template"] == "none"
    added = owner_client.patch(url, json={"msa_template": "Consulting Agreement.md"}).json()
    assert _listed(db_session, proposal["id"]) == [defaults["msa"]["id"], defaults["nda"]["id"], defaults["dpa"]["id"]]
    assert added["msa_template"] == "Consulting Agreement.md"
    unknown = owner_client.patch(url, json={"msa_template": "Nowhere.md"})
    assert unknown.status_code == 400 and "MSA template not found" in unknown.text


def test_an_offerings_default_contracts_are_validated_and_read_back(owner_client, signed_in, defaults):
    other = signed_in(person("owner", GLOBEX))
    foreign = _contract(other, MSA)
    created = _offering(owner_client, "privacy", default_contract_ids=[defaults["dpa"]["id"], defaults["nda"]["id"]])
    assert created["default_contract_ids"] == [defaults["dpa"]["id"], defaults["nda"]["id"]]
    assert _offering(owner_client, "follows")["default_contract_ids"] is None
    for bad in ([foreign["id"]], [str(uuid4())], [defaults["dpa"]["id"]] * 2):
        response = owner_client.post("/api/v1/offerings", json={"name": "Bad", "profile": {"key": "bad"},
                                                                 "default_contract_ids": bad})
        assert _refused_fields(response) == {"default_contract_ids"}
        response = owner_client.patch("/api/v1/offerings/privacy", json={"default_contract_ids": bad})
        assert _refused_fields(response) == {"default_contract_ids"}
    updated = owner_client.patch("/api/v1/offerings/privacy", json={"default_contract_ids": []})
    assert updated.status_code == 200 and updated.json()["default_contract_ids"] == []
    cleared = owner_client.patch("/api/v1/offerings/privacy", json={"default_contract_ids": None}).json()
    assert cleared["default_contract_ids"] is None
    assert owner_client.get("/api/v1/offerings/privacy").json()["default_contract_ids"] is None
    unused = _contract(owner_client, DPA, title="Unused DPA")
    owner_client.patch("/api/v1/offerings/privacy", json={"default_contract_ids": [unused["id"]]})
    assert owner_client.delete(f"/api/v1/contracts/{unused['id']}").json()["status"] == "archived"
    response = owner_client.patch("/api/v1/offerings/follows", json={"default_contract_ids": [unused["id"]]})
    assert _refused_fields(response) == {"default_contract_ids"}


def test_a_contract_on_a_list_is_archived_and_seeding_skips_archived_contracts(owner_client, defaults, db_session):
    _offering(owner_client, "privacy", default_contract_ids=[defaults["dpa"]["id"]])
    deleted = owner_client.delete(f"/api/v1/contracts/{defaults['dpa']['id']}")
    assert deleted.json()["status"] == "archived"
    created = _create_proposal(owner_client, _client_id(db_session), offering_key="privacy").json()
    assert _listed(db_session, created["id"]) == [] and created["msa_template"] == "none"
    proposal = _create_proposal(owner_client, _client_id(db_session)).json()
    assert owner_client.delete(f"/api/v1/contracts/{defaults['nda']['id']}").json()["status"] == "archived"
    assert _listed(db_session, proposal["id"]) == [defaults["msa"]["id"], defaults["nda"]["id"]]  # kept on the bid
    later = _create_proposal(owner_client, _client_id(db_session)).json()
    assert _listed(db_session, later["id"]) == [defaults["msa"]["id"]]


def test_included_contracts_resolves_lists_snapshots_and_the_legacy_path(owner_client, defaults, db_session, tmp_path,
                                                                         monkeypatch):
    from app.services.proposal_contracts import included_contracts

    created = _create_proposal(owner_client, _client_id(db_session), contract_ids=[
        defaults["nda"]["id"], defaults["msa"]["id"]]).json()
    proposal = db_session.get(Proposal, UUID(created["id"]))
    row = db_session.exec(select(ProposalContract).where(ProposalContract.proposal_id == proposal.id,
                                                         ProposalContract.contract_id == UUID(defaults["msa"]["id"]))).one()
    row.body_snapshot, row.version_snapshot = "Frozen MSA text", 1
    db_session.add(row)
    db_session.commit()
    entries = included_contracts(db_session, proposal)
    assert [(entry.title, entry.kind, entry.filename, entry.body, entry.legacy) for entry in entries] == [
        ("Mutual Non-Disclosure Agreement", "nda", "Mutual Non-Disclosure Agreement.md", NDA["body_markdown"], False),
        ("Consulting Agreement", "msa", "Consulting Agreement.md", "Frozen MSA text", False)]
    assert (entries[1].snapshot_version, entries[1].live_version, entries[1].archived) == (1, 1, False)

    legacy = make_proposal(db_session, ACME)
    legacy.msa_template = "Consulting Agreement.md"
    db_session.add(legacy)
    db_session.commit()
    entries = included_contracts(db_session, legacy)
    assert [(entry.title, entry.kind, entry.body, entry.legacy, str(entry.contract_id)) for entry in entries] == [
        ("Master Services Agreement", "msa", MSA["body_markdown"], True, defaults["msa"]["id"])]
    _legacy_file(tmp_path, monkeypatch, text="File text")
    legacy.msa_template = "MSA-2024.md"
    assert [(entry.body, entry.contract_id) for entry in included_contracts(db_session, legacy)] == [("File text", None)]
    legacy.msa_template = "none"
    assert included_contracts(db_session, legacy) == []


def _refuse(*_args, **_kwargs):
    raise file_store.StorageError("bucket refused")


def test_a_library_file_name_passes_validation_with_no_bucket_call(owner_client, defaults, db_session, monkeypatch):
    for name in ("publish", "materialize", "stored", "pull_tree", "discard"):
        monkeypatch.setattr(file_store, name, _refuse)
    client_id = _client_id(db_session)
    created = _create_proposal(owner_client, client_id, msa_template="Consulting Agreement.md")
    assert created.status_code == 200, created.text
    # An archived contract is not added to a list; its file name still validates for the single-MSA path.
    assert _create_proposal(owner_client, client_id, contract_ids=[defaults["nda"]["id"]]).status_code == 200
    assert owner_client.delete(f"/api/v1/contracts/{defaults['nda']['id']}").json()["status"] == "archived"
    legacy = _create_proposal(owner_client, client_id, msa_template="Mutual Non-Disclosure Agreement.md")
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["msa_template"] == "Mutual Non-Disclosure Agreement.md"
    assert _listed(db_session, legacy.json()["id"]) == []
    proposal = make_proposal(db_session, ACME)
    patched = owner_client.patch(f"/api/v1/proposals/{proposal.id}", json={"msa_template": "Consulting Agreement.md"})
    assert patched.status_code == 200, patched.text
    assert _listed(db_session, proposal.id) == []          # a proposal with no list stays on the single-MSA path
    monkeypatch.setattr(file_store, "stored", lambda path: False)
    unknown = _create_proposal(owner_client, client_id, msa_template="Nowhere.md")
    assert unknown.status_code == 400
    assert unknown.json()["detail"].startswith("MSA template not found: Nowhere.md. Upload it under Contracts")


def test_archived_only_library_does_not_reactivate_legacy_default(owner_client, db_session):
    from app.services.proposal_contracts import creation_contracts

    def choose():
        return creation_contracts(db_session, ACME, sent_contract_ids=None, sent_msa_template=None)

    assert choose() is None
    msa = _contract(owner_client, MSA)
    _offering(owner_client, "legacy", default_contract_ids=[msa["id"]])
    assert owner_client.delete(f"/api/v1/contracts/{msa['id']}").json()["status"] == "archived"
    assert choose() == []


def test_contract_patch_survives_failed_profile_read(owner_client, proposal, library, db_session, monkeypatch):
    from app.api.routes import proposals

    def unavailable(session):
        raise ValueError("unavailable")

    monkeypatch.setattr(proposals, "get_profile", unavailable)
    ids = [library["msa"]["id"]]
    result = owner_client.patch(f"/api/v1/proposals/{proposal.id}", json={"status": "sent", "contract_ids": ids})
    assert result.status_code == 200, result.text
    assert result.json()["msa_template"] == "Consulting Agreement.md"
    assert _listed(db_session, proposal.id) == ids
