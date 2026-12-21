# ruff: noqa: F401,F811
from app.services.setup_fill.sections import example
from tests.settings_fixtures import GLOBEX, KINDS, http, person, signed_in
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


def test_interview_excludes_the_first_brief_and_internal_pricing(member):
    for step in ("internal_pricing", "unknown", "proposal.brief"):
        assert member.post(BASE + "/interview/answer", json={"section": step, "text": "Hello"}).status_code == 422
    result = member.post(BASE + "/interview/answer", json={"section": "proposal",
                                                          "text": block(example("master"))}).json()
    assert {s["id"] for s in result["sections"]} == {"proposal.visual_style", "proposal.defaults"}
