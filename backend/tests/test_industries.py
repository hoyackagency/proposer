"""Which kind of work a proposal has, the questions it asks, the note for the writer, and the examples in setup."""
# ruff: noqa: F401,F811

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlmodel import select

from app.api.routes import interviews
from app.models import Campaign, Proposal, QARecord
from app.schemas.offering import OfferingPlanning, OfferingProfile
from app.schemas.org_settings import DocumentDefaults, PlanningTemplatesSettings, WorkspacePlanningTemplate
from app.services.industries.content import CONTENT, INDUSTRIES
from app.services.industries.notes import writer_note
from app.services.industries.resolve import CHOOSE_A_SERVICE, SERVICE_DOES_NOT_SAY, kind_of_work
from app.services.offerings import _profile_columns
from app.services.proposal_definition import DefinitionInput, with_definition
from app.services.proposal_sources import _interview_blocks
from app.services.settings_store import current_version, get_org_settings, write_group
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, http, make_proposal, person, signed_in

MSSP = "Managed security services (MSSP)"


@pytest.fixture
def sign_in_on(monkeypatch):
    monkeypatch.setattr("app.core.auth.enabled", lambda: True)


def write(session, group, value):
    write_group(session, CLIENT_ORG, group, value, expected_version=current_version(session, CLIENT_ORG), actor=OLIVE)
    session.commit()


def default_template(session, key):
    current = get_org_settings(session, CLIENT_ORG).document_defaults
    write(session, "document_defaults", DocumentDefaults(**{**current.model_dump(), "document_profile": key}))


def service(session, key, template="msp", planning=True, active=True):
    profile = OfferingProfile(key=key, planning=OfferingPlanning(enabled=planning, document_profile=template, kinds=["raci"]))
    row = Campaign(name=key, kind="offering", organization_id=CLIENT_ORG, is_active=active, **_profile_columns(profile))
    session.add(row)
    session.commit()
    return row


def proposal_on(session, template, organization=CLIENT_ORG, **fields):
    proposal = make_proposal(session, organization)
    for name, value in {"document_profile": template, **fields}.items():
        setattr(proposal, name, value)
    session.add(proposal)
    session.commit()
    return proposal


def kind(session, proposal):
    found = kind_of_work(session, proposal)
    return found.industry.key if found.industry else found.message


def test_no_kind_of_work_inside_for_private_drafts_and_for_older_proposals(db_session, sign_in_on):
    assert kind(db_session, proposal_on(db_session, "msp", ACME)) is None
    proposal = proposal_on(db_session, "msp")
    assert kind(db_session, proposal) == "msp"
    first_day = datetime.combine(CONTENT.applies_from, datetime.min.time(), timezone.utc)
    proposal.created_at = first_day
    assert kind(db_session, proposal) == "msp"
    proposal.created_at = first_day - timedelta(seconds=1)
    assert kind(db_session, proposal) is None and writer_note(db_session, proposal, fixed_price=True) == ""
    private = Proposal(client_id=uuid4(), title="Draft", organization_id=CLIENT_ORG, membership_id=uuid4(), document_profile="msp")
    assert kind(db_session, private) is None


def test_general_formal_and_blank_templates_have_none_and_a_copy_counts_as_its_original(db_session, sign_in_on):
    documents = [{"kind": "raci", "title": "Who does what"}]
    own = [WorkspacePlanningTemplate(key="ws_soc", name="Our SOC", based_on="mssp", methodology="sfp", documents=documents),
           WorkspacePlanningTemplate(key="ws_blank", name="Blank", methodology="sfp", documents=documents)]
    write(db_session, "planning_templates", PlanningTemplatesSettings(templates=own))
    for template in ("general", "gov", "agency", "ws_blank", "ws_gone"):
        assert kind(db_session, proposal_on(db_session, template)) is None
    copy = proposal_on(db_session, "ws_soc")
    assert kind(db_session, copy) == "mssp" and kind_of_work(db_session, copy).name == MSSP


def test_a_default_alone_is_no_proof_once_a_service_is_of_another_kind(db_session, sign_in_on):
    default_template(db_session, "mssp")
    proposal = proposal_on(db_session, "mssp")
    assert kind(db_session, proposal) == "mssp"
    watching = service(db_session, "watching", "mssp")
    service(db_session, "old", "msp", active=False)
    plain = service(db_session, "plain", planning=False)
    assert kind(db_session, proposal) == "mssp"
    service(db_session, "care", "msp")
    assert kind(db_session, proposal) == CHOOSE_A_SERVICE
    assert kind(db_session, proposal_on(db_session, "mssp", offering_id=watching.id)) == "mssp"
    assert kind(db_session, proposal_on(db_session, "mssp", offering_id=plain.id)) == SERVICE_DOES_NOT_SAY
    assert kind(db_session, proposal_on(db_session, "msp")) == "msp"  # not the default: somebody chose it


def trade_url(proposal):
    return f"/api/v1/proposals/{proposal.id}/interview/trade"


def test_the_questions_follow_the_answers(signed_in, db_session):
    member = signed_in(person("member", CLIENT_ORG))
    proposal = proposal_on(db_session, "mssp")
    url = trade_url(proposal)
    body = member.get(url).json()
    assert body["kind_of_work"] == {"key": "mssp", "name": MSSP} and body["message"] is None
    assert [q["key"] for q in body["questions"]] == [
        "trade.who_monitors", "trade.containment", "trade.incident_notice", "trade.frameworks", "driver.endpoints", "driver.sites"]
    first = body["questions"][0]
    assert first["needed"] and first["answer"] == "" and [c["key"] for c in first["choices"]] == ["own", "partner", "both", "none"]

    def after(answer):
        res = member.put(url + "/trade.who_monitors", json={"answer": answer})
        assert res.status_code == 200, res.text
        return {q["key"]: q for q in res.json()["questions"]}

    own = after("own")
    assert own["trade.who_monitors"]["answer"] == "own"
    assert {"driver.coverage_hours", "driver.log_sources", "driver.log_volume", "driver.alert_volume"} <= set(own)
    partner = after("partner")
    assert "driver.coverage_hours" in partner and "driver.log_sources" not in partner
    assert "driver.coverage_hours" not in after("none") and "driver.coverage_hours" not in after("")
    rows = db_session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id)).all()
    assert rows == []


def test_an_answer_replaces_the_one_before_and_is_kept_as_typed(signed_in, db_session):
    member = signed_in(person("member", CLIENT_ORG))
    proposal = proposal_on(db_session, "mssp")
    url = trade_url(proposal) + "/driver.endpoints"
    rows = lambda: db_session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id)).all()
    assert member.put(url, json={"answer": " 140, from the client's list "}).status_code == 200
    db_session.add(QARecord(proposal_id=proposal.id, section="x", question_key="driver.endpoints", question="?", answer="9"))
    db_session.commit()
    assert member.put(url, json={"answer": "150"}).status_code == 200
    db_session.expire_all()
    assert [(r.question_key, r.answer, r.question) for r in rows()] == [
        ("driver.endpoints", "150", CONTENT.shared.drivers["endpoints"].ask)]
    body = member.put(url, json={"does_not_apply": True}).json()
    devices = next(q for q in body["questions"] if q["key"] == "driver.endpoints")
    assert devices["does_not_apply"] and devices["answer"] == "" and devices["label"] == "Devices"
    db_session.expire_all()
    assert [r.answer for r in rows()] == ["Does not apply"]
    # The same quantity in another kind of work keeps its answer.
    proposal.document_profile = "msp"
    db_session.add(proposal)
    db_session.commit()
    shared = {q["key"]: q for q in member.get(trade_url(proposal)).json()["questions"]}
    assert shared["driver.endpoints"]["does_not_apply"] and "trade.who_monitors" not in shared


def test_refusals_and_a_running_review(signed_in, db_session, monkeypatch):
    member = signed_in(person("member", CLIENT_ORG))
    proposal = proposal_on(db_session, "mssp")
    url = trade_url(proposal)
    assert member.put(url + "/trade.who_monitors", json={"answer": "somebody"}).status_code == 422
    for key in ("driver.users", "driver.", "what_is_your_pain"):
        assert member.put(f"{url}/{key}", json={"answer": "5"}).status_code == 404
    assert member.put(url + "/driver.endpoints", json={"answer": "x" * 2001}).status_code == 422
    general = proposal_on(db_session, "general")
    assert member.get(trade_url(general)).json() == {"kind_of_work": None, "message": None, "questions": []}
    assert member.put(trade_url(general) + "/driver.endpoints", json={"answer": "5"}).status_code == 404
    assert signed_in(person("viewer", CLIENT_ORG)).put(url + "/driver.endpoints", json={"answer": "5"}).status_code == 403
    assert signed_in(person("owner", ACME)).get(url).status_code == 404
    monkeypatch.setattr(interviews, "review_in_progress", lambda _session, _id: True)
    busy = member.put(url + "/driver.endpoints", json={"answer": "5"})
    assert busy.status_code == 409 and busy.json()["detail"] == interviews.REVIEW_IN_PROGRESS
    assert member.get(url).status_code == 200


def test_the_interview_counts_only_its_own_eleven_questions(signed_in, db_session):
    member = signed_in(person("member", CLIENT_ORG))
    proposal = proposal_on(db_session, "mssp")
    base = f"/api/v1/proposals/{proposal.id}/interview"
    member.put(base + "/trade/driver.endpoints", json={"answer": "140"})
    db_session.add(QARecord(proposal_id=proposal.id, section="x", question_key="meeting_notes", question="?", answer="Notes"))
    db_session.commit()
    assert member.get(base + "/status").json()["answered_count"] == 0
    for _ in range(11):
        assert member.post(base + "/answer", json={"answer": "Yes"}).status_code == 200
    status = member.get(base + "/status").json()
    assert status["answered_count"] == status["total_count"] == 11 and status["complete"]
    assert "140" not in _interview_blocks(db_session, proposal.id)[0]


def test_a_rewrite_reads_one_number_for_one_thing():
    pid = uuid4()
    ask = CONTENT.shared.drivers["endpoints"].ask
    row = QARecord(proposal_id=pid, section="x", question_key="driver.endpoints", question=ask, answer="150")
    late = QARecord(proposal_id=pid, section="x", question_key="driver.sites", question="How many offices?", answer="2")
    other = QARecord(proposal_id=pid, section="x", question_key="what_is_your_pain", question="What is their pain?", answer="Slow")
    brief = DefinitionInput(uuid4(), f"Q: {ask}\nA: 140\n\nQ: What is their pain?\nA: Slow")
    read = with_definition([row, late, other], pid, brief)
    assert [r.question_key for r in read] == ["driver.sites", "what_is_your_pain", "meeting_notes"]


def test_the_note_names_what_is_missing(db_session, sign_in_on):
    proposal = proposal_on(db_session, "mssp")

    def answer(key, text):
        db_session.add(QARecord(proposal_id=proposal.id, section="x", question_key=key, question="?", answer=text))
        db_session.commit()

    note = writer_note(db_session, proposal, fixed_price=False)
    assert note.startswith(f"Kind of work: {MSSP}. {INDUSTRIES['mssp'].note}\n")
    assert "Not stated by the client: devices. Not answered: \"Who watches the client's systems" in note
    assert "Name the quantity" not in note
    answer("trade.who_monitors", "Our own staff")
    note = writer_note(db_session, proposal, fixed_price=True)
    assert note.endswith("Not stated by the client: devices, hours of cover, log sources. If the text relies on one of these, state "
                         "it as our assumption and say it must be confirmed. Name the quantity the price covers, as our assumption.")
    for key, text in (("driver.endpoints", "140"), ("driver.coverage_hours", "40"), ("driver.log_sources", "Does not apply")):
        answer(key, text)
    assert writer_note(db_session, proposal, fixed_price=True) == f"Kind of work: {MSSP}. {INDUSTRIES['mssp'].note}"
    assert writer_note(db_session, proposal_on(db_session, "general"), fixed_price=True) == ""
    assert writer_note(db_session, proposal_on(db_session, "mssp", ACME), fixed_price=True) == ""


def test_the_list_of_kinds_of_work_opens_the_service_form(signed_in, db_session):
    owner = signed_in(person("owner", CLIENT_ORG))
    items = owner.get("/api/v1/industries").json()["industries"]
    assert [item["key"] for item in items] == list(INDUSTRIES)
    examples = [example for item in items for example in item["examples"]]
    assert all(2 <= len(item["examples"]) <= 4 for item in items)
    assert not [e for e in examples if e["charge"] == "monthly" or "default_billing_rate" in e]
    assert not {"note", "checks", "own_checks", "facts"} & set(items[0])
    for example in examples:
        sent = {name: value for name, value in example.items() if name != "charge"}
        res = owner.post("/api/v1/offerings", json={**sent, "default_billing_rate": 150})
        assert res.status_code == 201, res.text


def test_the_setup_examples_follow_the_kind_of_work(signed_in, db_session, monkeypatch):
    owner = signed_in(person("owner", CLIENT_ORG))
    url = "/api/v1/setup/interview/next"
    after = {"services": ["account", "business"], "experience": ["account", "business", "services"],
             "facts": ["account", "business", "services", "experience"]}
    before = {step: owner.get(url, params={"passed_over": passed}).json() for step, passed in after.items()}
    default_template(db_session, "erp_crm")
    for step, passed in after.items():
        question = owner.get(url, params={"passed_over": passed}).json()
        assert question["section"] == step and question["question"] == before[step]["question"]
        assert question["example"] == getattr(INDUSTRIES["erp_crm"].setup, step) != before[step]["example"]
    assert owner.get(url).json()["example"] == "Sam Lee, sam@example.com"
