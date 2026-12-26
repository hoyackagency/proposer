"""What an owner says fills in their setup: the whole text goes to the batch read, and only what that read says is told."""
import httpx
import pytest

from proposer_mcp.client import ProposerClient, ProposerError
from proposer_mcp.server import build_server
from proposer_mcp.tools import setup_source
from tests.test_planning_tools import FakeClient, call

FILL = "0b9f1f0e-1111-4222-8333-444455556666"
TEXT = "Pine Mill repairs saws. We charge 175 an hour. " * 400


def field(path, label, value, hold=None, made=None, status="empty", sources=(1,)):
    decision = made and {"state": "saved", "automatic": True, "at": made}
    return {"path": path, "label": label, "proposed": value, "status": status, "hold": hold, "decision": decision,
            "source_ids": list(sources)}


def fill(status="completed", *fields, **more):
    return {"id": FILL, "status": status, "created_at": "2026-12-25T10:00:00", "sections": [{"fields": list(fields)}], **more}


class Api(FakeClient):
    """Answers with each of `answers` in turn, and raises those that are errors."""

    def __init__(self, *answers):
        super().__init__()
        self.answers, self.forms = list(answers), []

    def request(self, method, path, *, params=None, json=None, data=None, timeout=None):
        super().request(method, path, params=params, json=json, timeout=timeout)
        self.forms.append(data)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def ask(api, tool, **args):
    return call(build_server(api), tool, args)


def told(result):
    import json

    return json.loads(result[0][0].text)


def test_the_whole_text_is_read_saved_and_told_with_what_is_held_back(monkeypatch):
    monkeypatch.setattr(setup_source, "sleep", lambda _: None)
    after = "2026-12-25T10:01:00Z"
    done = fill("completed",
                field("services.commercial.default_billing_rate", "Hourly rate", 175.0, made=after),
                field("services.offerings[0]", "Service: Saw repair", {"name": "Saw repair", "description": "x"}, made=after),
                field("facts.facts[0]", "Business fact", "Since 1990", made="2026-12-24T10:00:00Z"),  # an earlier read's
                field("facts.facts[1]", "Business fact", "Money back, always.", hold="commitment"),
                field("facts.facts[2]", "Business fact", "Guessed", hold="guess"),
                field("facts.facts[3]", "Business fact", "Known", status="same"),
                field("facts.facts[4]", "Business fact", "Held back before", hold="commitment", sources=[3]),
                sources=[{"id": 1, "name": "Pasted text 1", "asks": None}, {"id": 2, "name": "other.example", "asks": "now"},
                         {"id": 3, "name": "earlier.example", "asks": "later"}])
    api = Api(fill("queued"), fill("running"), fill("completed"), done)
    answer = told(ask(api, "fill_setup_from_text", text=TEXT, websites=["pinemill.example"], section="services"))
    assert api.forms[0] == {"texts": [TEXT], "urls": ["pinemill.example"], "fill_in": True, "chat": "message"}  # for every part, not only the one asked about
    assert [one[:2] for one in api.calls] == [("POST", "/setup/autofill/batch"), ("GET", f"/setup/autofill/{FILL}"),
                                              ("GET", f"/setup/autofill/{FILL}"), ("POST", f"/setup/autofill/{FILL}/save-stated")]
    assert answer["status"] == "completed"
    assert [(one["path"], one["value"]) for one in answer["filled"]] == [
        ("services.commercial.default_billing_rate", 175.0), ("services.offerings[0]", "Saw repair")]
    assert [(one["label"], one["why"]) for one in answer["held"]] == [("other.example", "whose"), ("Business fact", "commitment")]


def test_only_an_answer_that_says_nothing_on_its_own_is_read_again_for_its_question():
    name = field("business.identity.legal_name", "Legal name", "Pine Mill", made="2026-12-25T10:01:00Z")
    api = Api(fill(), fill(), fill(), fill("completed", name))
    assert told(ask(api, "fill_setup_from_text", text="Pine Mill", section="business"))["filled"][0]["value"] == "Pine Mill"
    assert [one for one in api.forms if one] == [{"texts": ["Pine Mill"], "urls": [], "fill_in": True, "chat": "message"},
                                                 {"texts": ["Pine Mill"], "urls": [], "fill_in": True, "chat": "message", "scope": ["business"]}]
    api = Api(fill(), fill())
    assert told(ask(api, "fill_setup_from_text", text="Pine Mill"))["filled"] == [] and not api.answers


def test_a_long_read_goes_on_and_is_asked_for_later(monkeypatch):
    monkeypatch.setattr(setup_source, "SECONDS", 2)
    reading = {"id": FILL, "status": "reading"}
    assert told(ask(Api(fill("queued")), "fill_setup_from_text", text="Pine Mill")) == reading
    assert told(ask(Api(fill("running")), "get_filled_setup")) == reading
    waits = fill("completed", field("facts.facts[4]", "Business fact", "Always", hold="commitment", sources=[3]))
    assert len(told(ask(Api(waits, waits), "get_filled_setup"))["held"]) == 1  # asked for by itself, all that waits is told
    api = Api(fill("completed"), fill("completed"))
    assert told(ask(api, "get_filled_setup")) == {"id": FILL, "status": "completed", "began": "2026-12-25T10:00:00", "filled": [], "held": []}
    assert api.calls[-1][1].endswith("/save-stated")
    assert told(ask(Api(ProposerError("x", status=404)), "get_filled_setup")) == {"status": "none"}


def test_a_refusal_is_told_in_its_own_sentence_and_other_failures_are_not_hidden():
    said = "This address can't be read. Paste the text instead."
    api = Api(ProposerError("POST -> 422", status=422, said=f"{said} (nothing_read)"))
    assert told(ask(api, "fill_setup_from_text", websites=["pinemill.example"])) == {"status": "refused", "message": said}
    assert told(ask(Api(fill("failed", error="It was empty.")), "fill_setup_from_text", text="x"))["message"] == "It was empty."
    with pytest.raises(Exception, match="500"):
        ask(Api(ProposerError("POST -> 500", status=500, said="secret")), "fill_setup_from_text", text="x")


def test_a_form_is_sent_as_one_and_an_error_keeps_its_status():
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(422, json={"detail": {"message": "No.", "code": "nothing_read"}})

    client = ProposerClient(base_url="http://test/api/v1", api_key="k")
    client._client = httpx.Client(base_url="http://test/api/v1", transport=httpx.MockTransport(answer))
    with pytest.raises(ProposerError) as caught:
        client.request("POST", "/setup/autofill/batch", data={"texts": ["a b", "c"], "urls": [], "fill_in": True})
    assert seen[0].headers["content-type"] == "application/x-www-form-urlencoded" and seen[0].content == b"texts=a+b&texts=c&fill_in=true"
    assert caught.value.status == 422 and caught.value.said == "No. (nothing_read)"


def test_an_undo_tells_what_was_put_back_and_what_somebody_changed_since():
    uid, rate, days = "00000000-0000-4000-8000-000000000001", "services.commercial.default_billing_rate", "services.commercial.validity_days"
    back, stays = field(rate, "Hourly rate", 130.0), field(days, "Days", 45)
    back["decision"], stays["decision"] = {"state": "undone"}, {"state": "saved"}
    changed = {"path": days, "message": "This was changed since. Edit it in Settings."}
    calls = []

    class Undo(FakeClient):
        def post(self, path, **more):
            calls.append((path, more))
            return {"fill": fill("completed", back, stays), "refused": [changed]}

    assert told(ask(Undo(), "undo_filled_setup", fill_id=uid, paths=[rate, days])) == {"undone": [rate], "refused": [changed]}
    assert calls == [(f"/setup/autofill/{uid}/undo", {"json": {"paths": [rate, days], "own": True}})]


def test_the_owners_own_words_are_passed_on_as_such_and_only_when_they_are():
    for more, chat in (({"own_words": True}, "words"), ({}, "message"), ({"own_words": True, "websites": ["pinemill.example"]}, "message")):
        done = fill("completed", field("facts.facts[0]", "Business fact", "x", hold="unsure"))
        api = Api(done, done)
        ask(api, "fill_setup_from_text", text="Our rate is 130", **more)
        assert api.forms[0]["chat"] == chat


def test_a_finished_read_is_told_through_the_real_client():
    """Live, December 26, 2026: our client refuses a "?" in a path, so every read that ended in time failed in this tool.
    The other tests here stand in for the client, and did not see it."""
    done = fill("completed", field("services.commercial.default_billing_rate", "Hourly rate", 130.0, hold="replaces", status="differs"))
    asked = []

    def answer(request):
        asked.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=done)

    client = ProposerClient("http://proposer.test/api/v1", api_key="made-up")
    client._client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(answer))
    result = told(ask(client, "fill_setup_from_text", text="Our hourly rate is 130 dollars", own_words=True))
    assert result["status"] == "completed" and [row["value"] for row in result["held"]] == [130.0]
    assert asked[-1] == ("POST", f"/api/v1/setup/autofill/{done['id']}/save-stated", {"own": "true"})
