# ruff: noqa: F811 -- pytest fixtures
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.core import auth, tenancy
from app.models import SetupFill
from app.services.setup_fill.sections import example
from app.services.upload_guard import MAX_UPLOAD_BYTES
from sqlmodel import Session, select
from tests.settings_fixtures import CLIENT_ORG, GLOBEX, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_parse import pdf, reply_text, word

ROOT = "/api/v1/setup/autofill"


def block(data):
    return "Example reply\n```northstar-setup\n" + json.dumps(data) + "\n```\n"


@pytest.fixture
def member(signed_in, monkeypatch):
    def resolve(_session, organization_id, *, person_id, **kwargs):
        return SimpleNamespace(id=person_id, role="owner")

    monkeypatch.setattr(auth, "resolve_membership", resolve)
    return signed_in(person("owner", CLIENT_ORG))


def test_paste_is_private_and_does_not_write_settings(member, signed_in, db_session):
    before = member.get("/api/v1/settings").json()
    response = member.post(ROOT, data={"text": block(example("step:business"))})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "completed" and result["path"] == "structured"
    assert result["source_kind"] == "paste"
    fields = {f["path"]: f for f in result["sections"][0]["fields"]}
    legal = fields["business.identity.legal_name"]
    assert legal["current"] == "" and legal["proposed"] == "Pinemill Studio LLC"
    assert legal["status"] == "empty" and legal["confidence"] == "provided" and legal["default_accept"]
    assert member.get("/api/v1/settings").json() == before
    url = ROOT + "/" + result["id"]
    assert member.get(url).json() == result
    stored = db_session.get(SetupFill, UUID(result["id"]))
    assert stored.source_text is None and stored.attachment is None and stored.source_chars > 0
    for org in (CLIENT_ORG, GLOBEX):
        assert signed_in(person("owner", org)).get(url).status_code == 404
    with Session(db_session.bind) as scoped:
        tenancy.scope(scoped, CLIENT_ORG)
        assert scoped.exec(select(SetupFill)).all() == []


def test_saved_values_are_protected_and_scope_is_strict(member):
    before = member.get("/api/v1/settings").json()
    identity = before["settings"]["identity"]
    identity.update(legal_name="Old Company", website="https://pinemill.example")
    patch = member.patch("/api/v1/settings/identity", json=identity, headers={"If-Match": str(before["version"])})
    assert patch.status_code == 200, patch.text
    result = member.post(ROOT, data={"text": block(example("master")), "scope": "section:business.identity"}).json()
    assert [s["id"] for s in result["sections"]] == ["business.identity"]
    fields = {f["path"]: f for f in result["sections"][0]["fields"]}
    assert fields["business.identity.legal_name"]["status"] == "differs"
    assert not fields["business.identity.legal_name"]["default_accept"]
    assert fields["business.identity.website"]["status"] == "same"


def test_invalid_color_does_not_block_signer(member):
    doc = example("master")
    doc["business"]["identity"]["colors"]["primary"] = "#FFFFFF"
    data = member.post(ROOT, data={"text": block(doc), "scope": "account,step:business"}).json()
    signer, identity = data["sections"]
    assert signer["state"] == "ready" and identity["state"] == "invalid"
    assert "contrast" in identity["fields"][0]["invalid_reason"]
    assert not identity["fields"][0]["default_accept"]
    # The card for a section that cannot be used still shows what was read.
    assert identity["fields"][0]["proposed"]["legal_name"] == doc["business"]["identity"]["legal_name"]


def test_all_sections_and_markdown_upload_are_equivalent(member):
    doc = example("master")
    doc["experience"]["past_performance"][0]["title"] = "Café déjà vu!!!"
    text = block(doc)
    pasted = member.post(ROOT, data={"text": text}).json()
    uploaded = member.post(ROOT, files={"file": ("answer.md", text)}).json()
    assert pasted["sections"] == uploaded["sections"]
    assert len(pasted["sections"]) == 12
    assert all(s["state"] == "ready" for s in pasted["sections"])
    items = {f["path"]: f for section in pasted["sections"] for f in section["fields"]}
    item = items["experience.past_performance[0]"]
    assert item["proposed"]["id"] == "cafe-deja-vu"
    assert item["status"] == "new_item" and not item["default_accept"]
    assert items["contracts.library[0]"]["status"] == "new_item"
    assert items["proposal.brief"]["proposed"] == doc["proposal"]["brief"]


@pytest.mark.parametrize(("filename", "encode"), [("reply.docx", word), ("reply.PDF", pdf)])
def test_uploaded_documents_match_paste(member, filename, encode):
    text = reply_text()
    pasted = member.post(ROOT, data={"text": text}).json()
    result = member.post(ROOT, files={"file": (filename, encode(text))})
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["status"] == "completed" and payload["path"] == "structured"
    assert payload["sections"] == pasted["sections"]


def test_failures_do_not_save_or_echo_input(member, db_session):
    bad = block({"format": "northstar-setup", "version": 2})
    assert "version 2" in member.post(ROOT, data={"text": bad}).text
    response = member.post(ROOT, data={"text": "private content"})
    assert response.status_code == 422 and "no_structured_reply" in response.text
    assert "private content" not in response.text
    assert member.post(ROOT, files={"file": ("bad.docx", b"x")}).status_code == 422
    response = member.post(ROOT, files={"file": ("large.md", b"x" * (MAX_UPLOAD_BYTES + 1))})
    assert response.status_code == 413 and "25 MB" in response.text
    assert db_session.exec(select(SetupFill)).all() == []


def test_no_membership_cannot_read_or_create(http):
    assert http.post(ROOT, data={"text": block(example("master"))}).status_code == 403
    assert http.get(f"{ROOT}/{uuid4()}").status_code == 404


def test_worker_rejects_ambiguous_and_oversized_replies(member, db_session):
    good = block(example("step:account"))
    duplicate = good.replace('"version": 1', '"version": 1, "version": 1')
    for text in (good + good, duplicate, good.replace("Director", "x" * (4 * 1024 * 1024))):
        response = member.post(ROOT, files={"file": ("reply.txt", text)})
        assert response.status_code == 422
    assert db_session.exec(select(SetupFill)).all() == []


def test_repeated_scope_and_unrecognized_scope(member):
    reply = block(example("master"))
    response = member.post(ROOT, data={"text": reply, "scope": ["business", "section:proposal.brief"]})
    assert [s["id"] for s in response.json()["sections"]] == ["business.identity", "proposal.brief"]
    assert member.post(ROOT, data={"text": reply, "scope": "internal_pricing"}).status_code == 422


def test_past_performance_csv_separates_invalid_rows_and_requires_explicit_consent(member):
    from app.services.setup_fill.sections import CSV_TEMPLATES

    template = CSV_TEMPLATES["past-performance.csv"]
    lines = [",".join(template.headers)]
    for title, consent in (("Market", "yes"), ("Hill", "NO"), ("Pine", "0"), ("Missing", "true")):
        lines.append(f"{title},Shop,Market,{consent},{'Review' if title != 'Missing' else ''},a; b,x; y,offer")
    csv = "\r\n".join(lines).encode("utf-8-sig")
    response = member.post(ROOT, files={"file": ("references.csv", csv)})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["path"] == "csv"
    fields = result["sections"][0]["fields"]
    assert [f["status"] for f in fields] == ["new_item"] * 3 + ["invalid"]
    assert [f["proposed"]["id"] for f in fields[:3]] == ["market", "hill", "pine"]
    item = fields[0]["proposed"]
    assert item["may_name_client"] is True and not fields[0]["default_accept"]
    assert item["outcomes"] == ["a", "b"] and item["tags"] == ["x", "y"]
    assert fields[1]["default_accept"] and fields[1]["proposed"]["may_name_client"] is False
    # The row without a summary was read. It says what to add, keeps its row number and can be completed.
    last = fields[-1]
    assert last["invalid_reason"] is None and [gap["field"] for gap in last["missing_fields"]] == ["summary"]
    assert last["note"] == "Row 5. Add a summary to use this past project." and not last["default_accept"]
    assert last["label"] == "Past project: Missing (row 5)" and last["proposed"]["title"] == "Missing"
    assert [f["label"] for f in fields[:2]] == ["Past project: Market (row 2)", "Past project: Hill (row 3)"]
    assert result["sections"][0]["state"] == "ready"


def test_offers_template_csv_upload_or_paste(member):
    template = member.get("/api/v1/setup/templates/offers.csv").text
    text = template + 'Managed IT,Monitor devices,Teams,"Report; Phone call",,Friendly,t_and_m,200\r\n'
    for source in ({"files": {"file": ("services.csv", text)}}, {"data": {"text": text}}):
        response = member.post(ROOT, **source)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["path"] == "csv"
        fields = result["sections"][0]["fields"]
        assert [field["status"] for field in fields] == ["new_item", "new_item"]
        assert fields[1]["proposed"]["deliverables"] == ["Report", "Phone call"]
        assert fields[1]["proposed"]["default_billing_rate"] == 200
        assert fields[1]["proposed"]["default_pricing_method"] == "t_and_m"


def test_library_duplicates_are_scoped_and_only_metadata_is_disclosed(member, db_session):
    from app.models import Campaign, ContractTemplate

    doc = example("master")
    for org, key in ((CLIENT_ORG, "service"), (GLOBEX, "other_service")):
        db_session.add(Campaign(organization_id=org, name="Website review", kind="offering", offering_key=key))
        db_session.add(ContractTemplate(organization_id=org, title="Confidentiality agreement", filename="nda.md",
                                        kind="nda", body_markdown="Existing body"))
    db_session.commit()
    response = member.post(ROOT, data={"text": block(doc)})
    assert response.status_code == 200, response.text
    sections = {s["id"]: s["fields"][0] for s in response.json()["sections"]}
    assert sections["services.offerings"]["current"]["key"] == "service"
    assert sections["contracts.library"]["status"] == "duplicate"
    assert "Existing body" not in response.text
