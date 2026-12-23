# ruff: noqa: F401,F811
from app.services.setup_fill.sections import example
from tests.settings_fixtures import CLIENT_ORG, GLOBEX, KINDS, http, person, signed_in
from tests.test_setup_fill_autofill import ROOT, block, member

BASE = "/api/v1/setup"


def test_first_question_and_scoped_fill(member, signed_in, monkeypatch):
    monkeypatch.setitem(KINDS, GLOBEX, "client")
    status = member.get(BASE + "/status").json()
    assert [step["id"] for step in status["steps"]] == [
        "account", "business", "services", "experience", "facts", "contracts", "proposal"]
    assert [step["complete"] for step in status["steps"]] == [False] * 6 + [True]
    assert status["next"] == "account"
    question = member.get(BASE + "/interview/next").json()
    assert question["section"] == "account" and question["example"]
    text = block(example("master"))
    for step in ["account", "business"]:
        answer = member.post(BASE + "/interview/answer", json={"section": step, "text": text})
        assert answer.status_code == 200, answer.text
        review = answer.json()
        assert {s["step"] for s in review["sections"]} == {step}
        assert member.get(BASE + "/status").json()["next"] == step
        accept = [f["path"] for s in review["sections"] for f in s["fields"] if f["default_accept"]]
        applied = member.post(ROOT + "/" + review["id"] + "/apply", json={"accept": accept})
        assert applied.status_code == 200, applied.text
    assert member.get(BASE + "/interview/next").json()["section"] == "services"
    assert signed_in(person("owner", GLOBEX)).get(BASE + "/status").json()["next"] == "account"


def test_the_experience_question_asks_what_kind_of_client_it_was():
    """A past project cannot be saved without a client type, so the question asks for one."""
    from app.services.setup_interview import QUESTIONS

    _, question, sample = QUESTIONS["experience"]
    assert "what kind of client was it for" in question and "independent retailer" in sample


def test_interview_excludes_the_first_brief_and_internal_pricing(member):
    for step in ("internal_pricing", "unknown", "proposal.brief"):
        assert member.post(BASE + "/interview/answer", json={"section": step, "text": "Hello"}).status_code == 422
    result = member.post(BASE + "/interview/answer", json={"section": "proposal",
                                                          "text": block(example("master"))}).json()
    assert {s["id"] for s in result["sections"]} == {"proposal.visual_style", "proposal.defaults"}


def _contracts_done(member):
    steps = member.get(BASE + "/status").json()["steps"]
    return next(step["complete"] for step in steps if step["id"] == "contracts")


def test_accepting_signer_does_not_complete_contracts_and_interview_finishes(member):
    sample = example("master")
    sample.pop("contracts")
    for step in ("account", "business", "services", "experience", "facts", "contracts"):
        assert not _contracts_done(member)
        assert member.get(BASE + "/interview/next").json()["section"] == step
        answer = block(sample) if step != "contracts" else "The initial term is 18 months."
        res = member.post(BASE + "/interview/answer", json={"section": step, "text": answer})
        assert res.status_code == 200
        review = res.json()
        assert not _contracts_done(member)
        fields = [f for section in review["sections"] for f in section["fields"]]
        if step == "contracts":
            assert len(fields) == 1 and fields[0]["path"] == "contracts.details.initial_term_months"
            assert fields[0]["proposed"] == 18 and not fields[0]["default_accept"]
        accept = [f["path"] for f in fields if f["status"] not in {"same", "invalid"}]
        applied = member.post(ROOT + "/" + review["id"] + "/apply", json={"accept": accept})
        assert applied.status_code == 200, applied.text
    assert member.get(BASE + "/status").json()["complete"]


def test_confirming_an_existing_term_needs_an_explicit_apply(member, signed_in, monkeypatch):
    res = member.post(BASE + "/interview/answer", json={"section": "contracts", "text": "Initial term: 12 months"})
    assert res.status_code == 200
    review = res.json()
    field = review["sections"][0]["fields"][0]
    assert field["status"] == "same" and not field["default_accept"]
    assert not _contracts_done(member)
    target = ROOT + "/" + review["id"] + "/apply"
    assert member.post(target, json={"accept": []}).status_code == 422
    assert not _contracts_done(member)
    assert member.post(target, json={"accept": [field["path"]]}).status_code == 200
    assert _contracts_done(member)
    colleague = signed_in(person("member", CLIENT_ORG))
    assert _contracts_done(colleague)
    assert colleague.get(ROOT + "/" + review["id"]).status_code == 404
    monkeypatch.setitem(KINDS, GLOBEX, "client")
    assert not _contracts_done(signed_in(person("owner", GLOBEX)))


def test_structured_contract_review_keeps_all_fields_opt_in(member):
    document = {"format": "northstar-setup", "version": 1, "contracts": {"details": {"initial_term_months": 24}}}
    res = member.post(BASE + "/interview/answer", json={"section": "contracts", "text": block(document)})
    assert res.status_code == 200
    saved = member.get(ROOT + "/" + res.json()["id"]).json()
    field = saved["sections"][0]["fields"][0]
    assert field["proposed"] == 24 and not field["default_accept"]
    assert not _contracts_done(member)


def test_contract_interview_copies_only_explicitly_supplied_text(member):
    text = "TEST FIXTURE  A\n\n  TEST FIXTURE B\n"
    answer = "Kind: nda\nTitle: Test fixture\nApproved text:\n" + text
    res = member.post(BASE + "/interview/answer", json={"section": "contracts", "text": answer})
    assert res.status_code == 200
    review = res.json()
    assert review["path"] == "structured"
    field = review["sections"][0]["fields"][0]
    assert field["proposed"]["body_markdown"] == text and not field["default_accept"]
    assert not field["proposed"]["include_by_default"]
    assert not _contracts_done(member)
    result = member.post(ROOT + "/" + review["id"] + "/apply", json={"accept": [field["path"]]})
    assert result.json()["contracts"][0]["status"] == "created"
    assert _contracts_done(member)


def test_ambiguous_or_incomplete_contract_text_is_not_inferred(member):
    for text in ("Write something for me", "12 or 24 months", "Initial term: 12 months. Another note.",
                 "Kind: nda\nTitle: Test\nApproved text:\n", "Initial term: 150 months"):
        res = member.post(BASE + "/interview/answer", json={"section": "contracts", "text": text})
        assert res.status_code == 422 and "approved" in res.json()["detail"].lower()
    assert not _contracts_done(member)


def test_a_batch_that_confirmed_the_contract_defaults_counts_without_an_applied_time(member, db_session):
    from tests.test_setup_fill_batch_routes import row

    def done():
        steps = member.get("/api/v1/setup/status").json()["steps"]
        return next(step["complete"] for step in steps if step["id"] == "contracts")

    fill = row()
    db_session.add(fill)
    db_session.commit()
    assert not done()
    fill.result_json = {"sections": [], "confirmed_contract_defaults": True}
    db_session.commit()
    assert fill.applied_at is None and done()
