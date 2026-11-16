"""Frozen quote versions (Task 8): content, hash, numbering, routes and the sent/accepted freeze."""
import json
from decimal import Decimal
from uuid import uuid4

from sqlmodel import select

from app.models import AgentRun
from app.models.proposal import Proposal
from app.models.quote import QuoteLine, QuoteVersion
from app.services import quote, quote_view
from tests.quote_fixtures import MONEY_FIELDS, all_keys, draft_with, mixed_quote, pricing_model, quote_line
from tests.test_msa_2026 import api  # noqa: F401
from tests.test_quote_api import adhoc, catalog_item, quote_api, seed_draft  # noqa: F401


def versions(s, proposal):
    s.expire_all()
    return list(s.exec(select(QuoteVersion).where(QuoteVersion.proposal_id == proposal.id)
                       .order_by(QuoteVersion.number)))


def test_freeze_creates_version_1_with_hash(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    http.post(f"{url}/lines", json=adhoc(unit_cost=300))
    resp = http.post(f"{url}/versions", json={})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["number"] == 1 and body["reason"] == "manual"
    assert len(body["content_hash"]) == 64 and int(body["content_hash"], 16) >= 0
    content = json.loads(body["content_json"])
    assert set(content) == {"lines", "terms", "totals", "draft_run_id"}
    assert [ln["name"] for ln in content["lines"]] == ["Discovery", "Build", "Firewall"]
    assert content["totals"]["labor_total"] == "1950.00"
    assert content["lines"][2]["unit_price"] == "499.99" and content["lines"][2]["quantity"] == "3.0000"
    assert content["lines"][2]["amount"] == "1499.97"
    # The cost (300) never reaches the frozen content: no unit_cost key anywhere, no line amount equal to it. The parsed
    # content is checked, not the text, which also holds a random draft_run_id.
    assert "unit_cost" not in all_keys(content)
    assert all(Decimal(ln[field]) != Decimal(300) for ln in content["lines"] for field in MONEY_FIELDS)
    assert all("id" not in ln for ln in content["lines"])
    run = s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).one()
    assert content["draft_run_id"] == str(run.id) and body["draft_run_id"] == str(run.id)


def test_freeze_same_content_returns_same_version(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    http.post(f"{url}/lines", json=adhoc())
    first = http.post(f"{url}/versions", json={"reason": "first"}).json()
    again = http.post(f"{url}/versions", json={"reason": "second"}).json()
    assert again["id"] == first["id"] and again["reason"] == "first"
    assert len(versions(s, proposal)) == 1


def test_freeze_after_edit_creates_version_2(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    line = http.post(f"{url}/lines", json=adhoc()).json()
    v1 = http.post(f"{url}/versions", json={}).json()
    assert http.patch(f"{url}/lines/{line['id']}", json={"quantity": 4}).status_code == 200
    v2 = http.post(f"{url}/versions", json={"reason": "qty"}).json()
    assert v2["number"] == 2 and v2["content_hash"] != v1["content_hash"] and v2["reason"] == "qty"
    stored = http.get(f"{url}/versions/1").json()
    assert stored["content_json"] == v1["content_json"] and stored["content_hash"] == v1["content_hash"]
    assert json.loads(http.get(f"{url}/versions/2").json()["content_json"])["lines"][2]["quantity"] == "4.0000"
    # going back to the earlier content is a new version, never a rewrite of the old one
    http.patch(f"{url}/lines/{line['id']}", json={"quantity": 3})
    v3 = http.post(f"{url}/versions", json={}).json()
    assert v3["number"] == 3 and v3["content_hash"] == v1["content_hash"]


def test_list_is_newest_first_without_content(quote_api):
    http, s, proposal, url = quote_api
    line = http.post(f"{url}/lines", json=adhoc()).json()
    http.post(f"{url}/versions", json={})
    http.patch(f"{url}/lines/{line['id']}", json={"quantity": 9})
    http.post(f"{url}/versions", json={})
    listed = http.get(f"{url}/versions").json()
    assert [v["number"] for v in listed] == [2, 1]
    assert all("content_json" not in v and len(v["content_hash"]) == 64 for v in listed)
    assert http.get(f"{url}/versions/7").status_code == 404
    assert http.get(f"/api/v1/proposals/{uuid4()}/quote/versions").status_code == 404


def test_freeze_without_draft_has_null_run_and_zero_labor(quote_api):
    http, s, proposal, url = quote_api
    http.post(f"{url}/lines", json=adhoc())
    body = http.post(f"{url}/versions", json={}).json()
    content = json.loads(body["content_json"])
    assert body["draft_run_id"] is None and content["draft_run_id"] is None
    assert content["totals"]["labor_total"] == "0.00" and [ln["name"] for ln in content["lines"]] == ["Firewall"]


def test_gov_proposal_versions_409_and_empty_lists(quote_api):
    http, s, proposal, url = quote_api
    proposal.proposal_template = "gov"
    s.add(proposal)
    s.commit()
    assert http.post(f"{url}/versions", json={}).status_code == 409
    assert http.get(f"{url}/versions").json() == []
    assert http.get(f"{url}/versions/1").status_code == 404


def test_status_sent_freezes(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    http.post(f"{url}/lines", json=adhoc())
    path = f"/api/v1/proposals/{proposal.id}"
    first = http.patch(path, json={"status": "sent"})
    assert first.status_code == 200, first.text
    rows = versions(s, proposal)
    assert [(v.number, v.reason) for v in rows] == [(1, "status:sent")]
    # the same status again, and other fields, never freeze
    assert http.patch(path, json={"status": "sent"}).status_code == 200
    assert http.patch(path, json={"title": "Renamed"}).status_code == 200
    assert len(versions(s, proposal)) == 1
    # accepted with nothing changed since: the existing version is reused, still one row
    assert http.patch(path, json={"status": "accepted"}).status_code == 200
    assert [(v.number, v.reason) for v in versions(s, proposal)] == [(1, "status:sent")]
    # a change in between gives accepted its own version
    line = s.exec(select(QuoteLine).where(QuoteLine.proposal_id == proposal.id)).one()
    http.patch(f"{url}/lines/{line.id}", json={"quantity": 8})
    assert http.patch(path, json={"status": "draft"}).status_code == 200
    assert http.patch(path, json={"status": "accepted"}).status_code == 200
    assert [(v.number, v.reason) for v in versions(s, proposal)] == [(1, "status:sent"), (2, "status:accepted")]


def test_status_change_to_other_values_or_empty_quote_does_not_freeze(quote_api):
    http, s, proposal, url = quote_api
    path = f"/api/v1/proposals/{proposal.id}"
    assert http.patch(path, json={"status": "sent"}).status_code == 200  # no lines, no draft
    assert versions(s, proposal) == []
    http.post(f"{url}/lines", json=adhoc())
    assert http.patch(path, json={"status": "draft"}).status_code == 200
    assert versions(s, proposal) == []


def test_status_sent_on_gov_proposal_does_not_freeze(quote_api):
    http, s, proposal, url = quote_api
    path = f"/api/v1/proposals/{proposal.id}"
    http.post(f"{url}/lines", json=adhoc())
    http.patch(path, json={"proposal_template": "gov"})
    assert http.patch(path, json={"status": "sent"}).status_code == 200
    assert versions(s, proposal) == []


def boom(*a, **k):
    raise RuntimeError("freeze exploded")


def status_of(s, proposal):
    s.expire_all()
    return s.get(Proposal, proposal.id).status


def best_effort_case(quote_api, monkeypatch, caplog, target, name):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    monkeypatch.setattr(target, name, boom)
    with caplog.at_level("WARNING"):
        resp = http.patch(f"/api/v1/proposals/{proposal.id}", json={"status": "sent"})
    assert resp.status_code == 200 and resp.json()["status"] == "sent"
    assert status_of(s, proposal) == "sent" and versions(s, proposal) == []
    assert any("quote freeze skipped" in r.getMessage() and str(proposal.id) in r.getMessage() for r in caplog.records)
    return http, s, proposal


def test_no_lines_bind_failure_never_blocks_status(quote_api, monkeypatch, caplog):
    best_effort_case(quote_api, monkeypatch, caplog, quote_view, "bound_latest_draft")


def test_no_lines_totals_failure_never_blocks_status(quote_api, monkeypatch, caplog):
    best_effort_case(quote_api, monkeypatch, caplog, quote, "totals")


def test_no_lines_hash_failure_never_blocks_status(quote_api, monkeypatch, caplog):
    best_effort_case(quote_api, monkeypatch, caplog, quote, "frozen_content")


def test_no_lines_malformed_writer_output_never_blocks_status(quote_api):
    http, s, proposal, url = quote_api
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}", output_json="", status="running"))
    s.commit()
    resp = http.patch(f"/api/v1/proposals/{proposal.id}", json={"status": "sent"})
    assert resp.status_code == 200 and status_of(s, proposal) == "sent" and versions(s, proposal) == []


def test_session_is_usable_after_a_best_effort_failure(quote_api, monkeypatch, caplog):
    http, s, proposal = best_effort_case(quote_api, monkeypatch, caplog, quote, "totals")
    monkeypatch.undo()
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"status": "accepted"}).status_code == 200
    assert status_of(s, proposal) == "accepted"
    assert [v.reason for v in versions(s, proposal)] == ["status:accepted"]


def test_with_lines_freeze_failure_is_409_and_status_unchanged(quote_api, monkeypatch):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    http.post(f"{url}/lines", json=adhoc())
    path = f"/api/v1/proposals/{proposal.id}"
    for target, name in ((quote_view, "bound_latest_draft"), (quote, "totals"), (quote, "frozen_content"),
                         (quote_view, "freeze")):
        with monkeypatch.context() as m:
            m.setattr(target, name, boom)
            resp = http.patch(path, json={"status": "sent"})
        assert resp.status_code == 409, name
        assert resp.json()["detail"] == "the quote could not be frozen, so the status was not changed: freeze exploded"
        assert status_of(s, proposal) == "draft" and versions(s, proposal) == []
    assert http.patch(path, json={"status": "sent"}).status_code == 200  # and a later healthy PATCH works


def test_catalog_change_does_not_change_frozen_content(quote_api):
    http, s, proposal, url = quote_api
    item = catalog_item(http, unit_cost=1000)
    http.post(f"{url}/lines", json={"item_id": item["id"], "quantity": 2, "scope_ref": "Prod"})
    v1 = http.post(f"{url}/versions", json={}).json()
    assert http.patch(f"/api/v1/catalog/items/{item['id']}", json={"unit_price": 9999, "name": "Renamed"}).status_code == 200
    assert http.delete(f"/api/v1/catalog/items/{item['id']}").status_code == 204
    assert http.get(f"{url}/versions/1").json()["content_json"] == v1["content_json"]
    again = http.post(f"{url}/versions", json={}).json()
    assert again["id"] == v1["id"]
    line = json.loads(v1["content_json"])["lines"][0]
    assert line["name"] == "Managed monitoring" and line["unit_price"] == "2500.00"


def test_hash_is_stable():
    proposal_a, draft_a = mixed_quote()
    proposal_b, draft_b = mixed_quote()
    proposal_b.quote_lines = list(reversed(proposal_b.quote_lines))  # inserted in another order, same positions
    text_a, hash_a = quote.frozen_content(proposal_a, draft_a, None)
    text_b, hash_b = quote.frozen_content(proposal_b, draft_b, None)
    assert text_a == text_b and hash_a == hash_b and len(hash_a) == 64
    assert "unit_cost" not in text_a and '"id"' not in text_a
    content = json.loads(text_a)
    assert [ln["name"] for ln in content["lines"]] == [
        "Discovery", "Build", "Managed DevOps", "Firewall appliance", "Extended monitoring", "Log storage"]
    assert content["lines"][0]["quantity"] == "10.0000" and content["lines"][0]["amount"] == "1250.00"
    assert content["lines"][2]["periods"] == 12 and content["lines"][2]["term_months"] == 12
    assert content["lines"][4]["optional"] is True and content["lines"][0]["clin"] is None
    assert content["terms"]["deposit_basis"] == "labor_only"
    assert content["totals"]["has_taxable"] is False and content["totals"]["term_months"] == 12
    assert content["totals"]["advance_percent"] == "20.00"
    assert text_a == json.dumps(content, sort_keys=True, separators=(",", ":"))
    # a changed quantity changes the hash
    proposal_a.quote_lines[0].quantity = Decimal("5")
    assert quote.frozen_content(proposal_a, draft_a, None)[1] != hash_a


def test_unit_cost_never_reaches_the_content():
    proposal, draft = mixed_quote()
    proposal.quote_lines[1].unit_cost = Decimal("123456.78")
    text, _ = quote.frozen_content(proposal, draft, None)
    assert "123456" not in text and "unit_cost" not in text


def test_racing_freeze_returns_the_winner(quote_api, monkeypatch):
    http, s, proposal, url = quote_api
    http.post(f"{url}/lines", json=adhoc())
    s.expire_all()
    proposal = s.get(Proposal, proposal.id)
    winner = quote_view.freeze(s, proposal, None, reason="winner")
    real = quote_view._latest_version
    calls = {"n": 0}

    def stale(session, proposal_id):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(session, proposal_id)

    monkeypatch.setattr(quote_view, "_latest_version", stale)
    loser = quote_view.freeze(s, proposal, None, reason="loser")
    assert loser.id == winner.id and len(versions(s, proposal)) == 1


def test_gov_status_change_never_reads_the_profile(quote_api, monkeypatch):
    import app.api.routes.proposals as routes

    http, s, proposal, url = quote_api
    path = f"/api/v1/proposals/{proposal.id}"
    assert http.patch(path, json={"proposal_template": "gov"}).status_code == 200
    monkeypatch.setattr(routes, "get_profile", boom)  # a stored profile row that fails validation
    resp = http.patch(path, json={"status": "sent"})
    assert resp.status_code == 200, resp.text
    assert status_of(s, proposal) == "sent" and versions(s, proposal) == []


def test_profile_failure_is_best_effort_without_lines_and_409_with_lines(quote_api, monkeypatch, caplog):
    import app.api.routes.proposals as routes

    http, s, proposal, url = quote_api
    path = f"/api/v1/proposals/{proposal.id}"
    monkeypatch.setattr(routes, "get_profile", boom)
    with caplog.at_level("WARNING"):
        assert http.patch(path, json={"status": "sent"}).status_code == 200
    assert status_of(s, proposal) == "sent" and versions(s, proposal) == []
    assert any("quote freeze skipped" in r.getMessage() and str(proposal.id) in r.getMessage() for r in caplog.records)
    assert http.patch(path, json={"status": "draft"}).status_code == 200
    http.post(f"{url}/lines", json=adhoc())
    caplog.clear()
    with caplog.at_level("WARNING"):
        resp = http.patch(path, json={"status": "sent"})
    assert resp.status_code == 409 and status_of(s, proposal) == "draft"
    assert any("quote freeze failed" in r.getMessage() and str(proposal.id) in r.getMessage() for r in caplog.records)


def test_fail_closed_freeze_logs_a_warning(quote_api, monkeypatch, caplog):
    http, s, proposal, url = quote_api
    http.post(f"{url}/lines", json=adhoc())
    monkeypatch.setattr(quote, "frozen_content", boom)
    with caplog.at_level("WARNING"):
        resp = http.patch(f"/api/v1/proposals/{proposal.id}", json={"status": "sent"})
    assert resp.status_code == 409
    assert any("quote freeze failed" in r.getMessage() and str(proposal.id) in r.getMessage()
               and "freeze exploded" in r.getMessage() for r in caplog.records)
