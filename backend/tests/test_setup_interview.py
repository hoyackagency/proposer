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


RATE = "services.commercial.default_billing_rate"


def _answer(member, text, section="services"):
    response = member.post(BASE + "/interview/answer", json={"section": section, "text": text})
    assert response.status_code == 200, response.text
    review = response.json()
    return review, {field["path"]: field for part in review["sections"] for field in part["fields"]}


def test_not_showing_prices_can_be_said_and_is_saved_after_a_yes(member):
    """Must-have 4: a 0 is an answer of its own. It is read back, never ticked, and not the same as no rate."""
    for text in ("0", "Don't show prices", "don\u2019t show any prices, please.", "No prices", "$0 an hour", "Hide my prices"):
        review, fields = _answer(member, text)
        assert fields[RATE]["proposed"] == 0 and fields[RATE]["own_yes"] and not fields[RATE]["default_accept"]
    services = lambda: next(s for s in member.get(BASE + "/status").json()["steps"] if s["id"] == "services")  # noqa: E731
    assert "Hourly rate" in services()["missing"]
    assert member.post(f"{ROOT}/{review['id']}/apply", json={"accept": [RATE]}).status_code == 200
    assert "Hourly rate" not in services()["missing"]
    assert member.get("/api/v1/settings").json()["settings"]["commercial"]["default_billing_rate"] == 0
    assert _answer(member, "$150 an hour")[1][RATE]["proposed"] == 150
    # Without a reader, another plain answer is still refused with today's sentence, and never becomes a 0.
    for text in ("We don't publish prices", "We do website reviews", "Our prices are not on the site"):
        assert member.post(BASE + "/interview/answer", json={"section": "services", "text": text}).status_code == 422
    question = "Say 'don't show prices' if you would rather not."
    from app.services.setup_interview import QUESTIONS
    assert question in QUESTIONS["services"][1]


def test_no_rate_is_never_read_as_zero(member):
    document = {"format": "northstar-setup", "version": 1}
    for value in (False, "", " "):
        _, fields = _answer(member, block({**document, "services": {"commercial": {"default_billing_rate": value}}}))
        assert fields and all(field["status"] == "invalid" for field in fields.values())
    offering = {"name": "Audit", "default_billing_rate": 0}
    text = block({**document, "services": {"commercial": {"default_billing_rate": 0}, "offerings": [offering]}})
    fields = _answer(member, text)[1]
    assert fields[RATE]["proposed"] == 0  # pasted by the person, so it can be said in an answer in our format too
    review = member.post(ROOT, files={"file": ("setup.md", text)}).json()  # a file is nobody's own words
    fields = {field["path"]: field for part in review["sections"] for field in part["fields"]}
    assert RATE not in fields and "default_billing_rate" not in fields["services.offerings[0]"]["proposed"]
    assert any("Only you can choose" in warning for warning in review["warnings"])


MISSING = ["Signer name", "Signer email", "Business name", "Legal name", "Hourly rate", "An offering", "A past project",
           "A writing rule or fact", "A contract or its details"]


def test_an_untouched_workspace_misses_exactly_these_nine_and_shows_our_starting_values(member):
    """A new feature must not add one: every finished workspace would be unfinished. A starting value is no answer."""
    status = member.get(BASE + "/status").json()
    assert [name for step in status["steps"] for name in step["missing"]] == MISSING
    assert status["can_set_up"] and status["message"] is None
    assert status["starting_note"] == "These are still our starting values. Change them in Settings, Proposals."
    assert [(item["label"], item["value"]) for item in status["starting_values"]] == [
        ("Payment", "20% deposit, then 30 days (fixed price). 20% in advance (hourly). 15 days (monthly)."),
        ("Expiration date", "none"), ("Kind of work", "General"),
        ("Shown on proposals", "graphs, at-a-glance page, cover")]


def test_a_starting_value_leaves_the_list_once_it_is_changed(member, db_session):
    from app.services import settings_store
    from tests.settings_fixtures import OLIVE

    def write(group, **values):
        settings_store.merge_group(db_session, CLIENT_ORG, group, lambda _: values, actor=OLIVE)

    write("commercial", validity_days=30, payment_terms={"fixed_price": {"net_days": 14}})
    write("document_defaults", document_profile="msp", include_visuals=False)
    values = member.get(BASE + "/status").json()["starting_values"]
    assert [(item["id"], item["value"]) for item in values] == [
        ("payment", "20% in advance (hourly). 15 days (monthly)."), ("shown", "graphs, at-a-glance page")]
    write("commercial", payment_terms={"hourly": {"net_days": 10}, "subscription": {"net_days": 10}})
    write("document_defaults", include_charts=False, include_glance=False)
    status = member.get(BASE + "/status").json()
    assert status["starting_values"] == [] and status["starting_note"] is None


def test_a_question_that_was_passed_over_does_not_come_back(member):
    def ask(*steps):
        return member.get(BASE + "/interview/next", params={"passed_over": steps}).json()

    assert ask("account")["section"] == "business" and ask("account")["passed_over"] == ["account"]
    assert ask("business")["section"] == "account"
    left = ask("account", "business", "services", "experience", "facts", "contracts")
    assert not left["complete"] and left["section"] is None and left["question"] is None
    assert left["message"] == ("Only what you passed over is left: About you, Business, Services, Past work, Rules and "
                               "facts and Contracts. You can answer it any time.")
    assert member.get(BASE + "/interview/next", params={"passed_over": "pricing"}).status_code == 422
    assert ask()["section"] == "account" and ask()["passed_over"] == []


def test_a_member_and_a_viewer_get_no_setup(signed_in, monkeypatch):
    from types import SimpleNamespace

    from app.core import auth

    for role in ("member", "viewer"):
        monkeypatch.setattr(auth, "resolve_membership",
                            lambda *_, person_id, role=role, **__: SimpleNamespace(id=person_id, role=role))
        client = signed_in(person(role, CLIENT_ORG))
        status = client.get(BASE + "/status").json()
        assert (status["can_set_up"], status["next"], status["message"]) == (False, None, "An owner sets up this workspace.")
        question = client.get(BASE + "/interview/next").json()
        assert question["section"] is None and question["message"] == "An owner sets up this workspace."
