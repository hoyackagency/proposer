"""The quote API on a proposal (Task 4): read, line edits, order, terms, apply-offering and create-time offering items."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import AgentRun, Client
from app.models.proposal import Proposal
from app.schemas.payment_terms import PaymentTerms
from app.services import quote_view
from app.services.engine_runs import service
from tests.engine_run_fixtures import synthetic_input
from tests.quote_fixtures import draft_with, pricing_model
from tests.test_engine_pricing_standard import fee, offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_offerings_api import body as offering_body

GOV_MESSAGE = "quote lines are available on standard proposals"


@pytest.fixture
def quote_api(api):
    http, s, proposal = api
    return http, s, proposal, f"/api/v1/proposals/{proposal.id}/quote"


def catalog_item(http, **over):
    payload = {"name": "Managed monitoring", "kind": "recurring_service", "billing": "monthly", "unit_price": 2500}
    payload.update(over)
    resp = http.post("/api/v1/catalog/items", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def adhoc(**over):
    payload = {"name": "Firewall", "kind": "physical_good", "billing": "one_time", "unit_price": 499.99,
               "quantity": 3, "scope_ref": "Edge firewalls"}
    payload.update(over)
    return payload


def seed_draft(s, proposal, model=None):
    draft = draft_with(model or pricing_model())
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}",
                   output_json=draft.model_dump_json()))
    s.commit()


def test_quote_empty_proposal(quote_api):
    http, s, proposal, url = quote_api
    body = http.get(url).json()
    assert body["lines"] == []
    assert body["terms"] == {"term_months": 12, "renewal": "renew", "deposit_basis": "labor_only", "deposit_period": None}
    assert body["totals"]["labor_total"] == 0 and body["totals"]["one_time_total"] == 0
    assert body["totals"]["monthly_recurring"] == 0 and body["totals"]["due_at_signing"] == 0
    assert [p["label"] for p in body["presets"]] == [
        "Project only", "Managed service, first month up front", "Hardware and install, deposit on goods"]
    assert body["presets"][1]["terms"] == {"term_months": 12, "renewal": "renew", "deposit_basis": "recurring_periods",
                                           "deposit_period": "month"}
    assert body["presets"][2]["terms"]["deposit_basis"] == "one_time_percent"


def test_unknown_proposal_is_404(quote_api):
    http, *_ = quote_api
    assert http.get(f"/api/v1/proposals/{uuid4()}/quote").status_code == 404
    assert http.post(f"/api/v1/proposals/{uuid4()}/quote/lines", json=adhoc()).status_code == 404


def test_add_line_from_catalog_item_snapshots(quote_api):
    http, s, proposal, url = quote_api
    item = catalog_item(http, unit_cost=1000, default_term_months=24)
    resp = http.post(f"{url}/lines", json={"item_id": item["id"], "quantity": 3, "scope_ref": "Production estate"})
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["item_id"] == item["id"] and created["quantity"] == 3 and created["unit_price"] == 2500
    assert created["unit_cost"] == 1000 and created["term_months"] == 24 and created["position"] == 0
    assert http.patch(f"/api/v1/catalog/items/{item['id']}", json={"unit_price": 9999, "name": "Renamed"}).status_code == 200
    line = http.get(url).json()["lines"][0]
    assert line["name"] == "Managed monitoring" and line["unit_price"] == 2500 and line["amount"] == 7500
    assert line["id"] == created["id"] and line["unit_cost"] == 1000
    assert http.delete(f"/api/v1/catalog/items/{item['id']}").status_code == 204
    # (this fixture's SQLite does not enforce ON DELETE SET NULL; Task 1's schema test covers item_id going null)
    line = http.get(url).json()["lines"][0]
    assert line["name"] == "Managed monitoring" and line["unit_price"] == 2500


def test_add_line_from_item_applies_overrides(quote_api):
    http, _, _, url = quote_api
    item = catalog_item(http)
    resp = http.post(f"{url}/lines", json={"item_id": item["id"], "scope_ref": "s", "unit_price": 2000, "name": "Custom",
                                           "term_months": 6})
    assert resp.status_code == 201
    assert resp.json()["unit_price"] == 2000 and resp.json()["name"] == "Custom" and resp.json()["term_months"] == 6
    bad = http.post(f"{url}/lines", json={"item_id": item["id"], "scope_ref": "s", "billing": "one_time"})
    assert bad.status_code == 422  # recurring_service cannot be one_time
    missing = http.post(f"{url}/lines", json={"item_id": str(uuid4()), "scope_ref": "s"})
    assert missing.status_code == 404


def test_add_ad_hoc_line_requires_scope_ref(quote_api):
    http, _, _, url = quote_api
    payload = adhoc()
    del payload["scope_ref"]
    assert http.post(f"{url}/lines", json=payload).status_code == 422
    assert http.post(f"{url}/lines", json=adhoc(scope_ref="  ")).status_code == 422
    item = catalog_item(http)
    assert http.post(f"{url}/lines", json={"item_id": item["id"]}).status_code == 422
    assert http.post(f"{url}/lines", json=adhoc()).status_code == 201


def test_lines_are_appended_in_order(quote_api):
    http, _, _, url = quote_api
    first = http.post(f"{url}/lines", json=adhoc(name="A")).json()
    second = http.post(f"{url}/lines", json=adhoc(name="B")).json()
    assert (first["position"], second["position"]) == (0, 1)
    assert [ln["name"] for ln in http.get(url).json()["lines"]] == ["A", "B"]


def test_line_before_any_draft_is_totalled(quote_api):
    http, _, _, url = quote_api
    http.post(f"{url}/lines", json={"name": "Managed DevOps", "kind": "recurring_service", "billing": "monthly",
                                    "unit_price": 2500, "scope_ref": "Prod"})
    totals = http.get(url).json()["totals"]
    assert totals["monthly_recurring"] == 2500 and totals["annual_recurring"] == 30000
    assert totals["labor_total"] == 0 and totals["first_year_total"] == 30000


def test_quote_includes_labor_from_latest_draft(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    http.post(f"{url}/lines", json=adhoc())
    body = http.get(url).json()
    assert [ln["name"] for ln in body["lines"]] == ["Discovery", "Build", "Firewall"]
    labor = body["lines"][0]
    assert labor["id"] is None and labor["kind"] == "labor" and labor["unit_cost"] is None and labor["amount"] == 1250
    assert body["lines"][2]["id"] is not None
    assert body["totals"]["labor_total"] == 1950
    assert body["totals"]["one_time_total"] == pytest.approx(1950 + 3 * 499.99)
    assert body["totals"]["advance_percent"] == 20 and body["totals"]["labor_deposit"] > 0


def test_engine_priced_proposal_lines_still_editable(offered):
    s, proposal, run, _ = offered
    http = TestClient(app)
    url = f"/api/v1/proposals/{proposal.id}/quote"
    created = http.post(f"{url}/lines", json=adhoc())
    assert created.status_code == 201, created.text
    patched = http.patch(f"{url}/lines/{created.json()['id']}", json={"quantity": 2})
    assert patched.status_code == 200, patched.text
    body = http.get(url).json()
    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == "R2@30")
    assert body["totals"]["labor_total"] == pytest.approx(float(row["fee"]))
    assert body["lines"][-1]["quantity"] == 2


def _engine_start_advance(s, proposal):
    schedule = quote_view.bound_latest_draft(s, proposal).engagement["schedule"]
    assert schedule.basis == "engine" and len(schedule.phases) > 1
    advances = {i.label: i.amount for i in schedule.invoices if i.label.endswith(" advance")}
    later = [p.id for p in schedule.phases[1:] if advances.get(f"{p.id} advance")]
    assert later, [(i.label, i.date) for i in schedule.invoices]  # later advances exist and are not counted
    return advances[f"{schedule.phases[0].id} advance"]


def test_engine_priced_due_at_signing_includes_the_start_advance(offered):
    import app.services.document_service as docs

    s, proposal, run, tmp_path = offered
    http = TestClient(app)
    url = f"/api/v1/proposals/{proposal.id}/quote"
    assert http.post(f"{url}/lines", json=adhoc()).status_code == 201
    assert http.put(f"{url}/terms", json={"deposit_basis": "one_time_percent"}).status_code == 200
    advance = _engine_start_advance(s, proposal)
    totals = http.get(url).json()["totals"]
    assert totals["labor_deposit"] > 0 and totals["labor_deposit"] == pytest.approx(advance)
    assert totals["due_at_signing"] == pytest.approx(advance + round(3 * 499.99 * totals["advance_percent"] / 100, 2))
    record = docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")  # no force: the export check passes
    assert "quote_total_mismatch" not in record.check_report_json
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    body, contract = text.split("# **Master Services Agreement**", 1)
    fees = contract.split("## **Fees and Payment**")[1].split("## **Support and Maintenance**")[0]
    row = f"| Due at signing | ${totals['due_at_signing']:,.2f} |"
    for part in (body, fees):
        assert row in part
        assert "Due at signing covers the project deposit" in part


def test_engine_priced_upwork_terms_have_no_labor_deposit(offered):
    s, proposal, run, tmp_path = offered
    proposal.upwork_safe = True
    proposal.payment_terms_json = PaymentTerms(type="upwork_escrow", advance_percent=20).model_dump_json()
    s.add(proposal)
    s.commit()
    rerun = service.create_run(s, proposal.id, synthetic_input(resources_max=3))  # as the Upwork-safe engine test does
    service.adopt(s, proposal.id, rerun.id)
    service.set_offer(s, proposal.id, rerun.id, "R2@30")
    s.refresh(proposal)
    http = TestClient(app)
    url = f"/api/v1/proposals/{proposal.id}/quote"
    assert http.post(f"{url}/lines", json=adhoc()).status_code == 201
    schedule = quote_view.bound_latest_draft(s, proposal).engagement["schedule"]
    assert schedule.terms.type == "upwork_escrow"
    assert _engine_start_advance(s, proposal) > 0  # the schedule has a start advance; Upwork escrow does not bill it at signing
    assert http.get(url).json()["totals"]["labor_deposit"] == 0


def test_patch_semantics(quote_api):
    http, _, _, url = quote_api
    line = http.post(f"{url}/lines", json=adhoc(unit_cost=300, term_months=None, clin="0001")).json()
    path = f"{url}/lines/{line['id']}"
    changed = http.patch(path, json={"quantity": 5}).json()
    assert changed["quantity"] == 5 and changed["unit_cost"] == 300 and changed["clin"] == "0001" and changed["name"] == "Firewall"
    cleared = http.patch(path, json={"unit_cost": None, "clin": None}).json()
    assert cleared["unit_cost"] is None and cleared["clin"] is None and cleared["quantity"] == 5
    assert http.patch(path, json={"scope_ref": "New scope"}).json()["scope_ref"] == "New scope"
    assert http.patch(path, json={"scope_ref": None}).status_code == 422
    assert http.patch(path, json={"scope_ref": ""}).status_code == 422
    assert http.patch(path, json={"name": None}).status_code == 422
    # kind alone moves the stored billing out of range: the merged row is re-checked
    assert http.patch(path, json={"kind": "recurring_service"}).status_code == 422
    both = http.patch(path, json={"kind": "recurring_service", "billing": "monthly"})
    assert both.status_code == 200 and both.json()["billing"] == "monthly"
    assert http.patch(path, json={"billing": "one_time"}).status_code == 422
    assert http.patch(f"{url}/lines/{uuid4()}", json={"quantity": 1}).status_code == 404


def test_line_of_another_proposal_is_404(quote_api):
    http, s, proposal, url = quote_api
    other = Proposal(client_id=proposal.client_id, title="Other")
    s.add(other)
    s.commit()
    foreign = http.post(f"/api/v1/proposals/{other.id}/quote/lines", json=adhoc()).json()
    assert http.patch(f"{url}/lines/{foreign['id']}", json={"quantity": 2}).status_code == 404
    assert http.delete(f"{url}/lines/{foreign['id']}").status_code == 404
    assert http.get(f"/api/v1/proposals/{other.id}/quote").json()["lines"][0]["quantity"] == 3


def test_delete_line(quote_api):
    http, _, _, url = quote_api
    line = http.post(f"{url}/lines", json=adhoc()).json()
    assert http.delete(f"{url}/lines/{line['id']}").status_code == 204
    assert http.get(url).json()["lines"] == []
    assert http.delete(f"{url}/lines/{line['id']}").status_code == 404


def test_reorder_requires_exact_set(quote_api):
    http, _, _, url = quote_api
    ids = [http.post(f"{url}/lines", json=adhoc(name=n)).json()["id"] for n in "ABC"]
    assert http.put(f"{url}/lines/order", json={"line_ids": ids[:2]}).status_code == 422
    assert http.put(f"{url}/lines/order", json={"line_ids": [*ids, str(uuid4())]}).status_code == 422
    assert http.put(f"{url}/lines/order", json={"line_ids": [ids[0], ids[0], ids[1]]}).status_code == 422
    ok = http.put(f"{url}/lines/order", json={"line_ids": [ids[2], ids[0], ids[1]]})
    assert ok.status_code == 200
    assert [ln["name"] for ln in http.get(url).json()["lines"]] == ["C", "A", "B"]


def test_terms_roundtrip_and_validation(quote_api):
    http, _, _, url = quote_api
    terms = {"term_months": 24, "renewal": "month_to_month", "deposit_basis": "recurring_periods", "deposit_period": "quarter"}
    assert http.put(f"{url}/terms", json=terms).status_code == 200
    assert http.get(url).json()["terms"] == terms
    bad = http.put(f"{url}/terms", json={"deposit_basis": "recurring_periods"})
    assert bad.status_code == 422
    assert http.get(url).json()["terms"] == terms


def test_gov_proposal_refused(quote_api):
    http, s, proposal, url = quote_api
    proposal.proposal_template = "gov"
    s.add(proposal)
    s.commit()
    item = catalog_item(http)
    for resp in (
        http.post(f"{url}/lines", json=adhoc()),
        http.patch(f"{url}/lines/{uuid4()}", json={"quantity": 2}),
        http.delete(f"{url}/lines/{uuid4()}"),
        http.put(f"{url}/lines/order", json={"line_ids": []}),
        http.put(f"{url}/terms", json={}),
        http.post(f"{url}/apply-offering"),
    ):
        assert resp.status_code == 409 and resp.json()["detail"] == GOV_MESSAGE
    body = http.get(url).json()
    assert body["lines"] == [] and body["totals"]["labor_total"] == 0 and len(body["presets"]) == 3
    assert body["terms"]["term_months"] == 12 and item


def test_apply_offering_needs_an_offering(quote_api):
    http, _, _, url = quote_api
    resp = http.post(f"{url}/apply-offering")
    assert resp.status_code == 409


def offering_with_required_item(http):
    assert http.post("/api/v1/offerings", json=offering_body()).status_code in (200, 201)
    item = catalog_item(http, name="Monitoring")
    put = http.put(f"/api/v1/offerings/data_pipelines/items/{item['id']}",
                   json={"item_id": item["id"], "quantity": 2, "scope_note": "Prod only"})
    assert put.status_code == 200, put.text
    return item


def test_create_proposal_with_offering_applies_required_items(db_session):
    http = TestClient(app)
    offering_with_required_item(http)
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.commit()
    resp = http.post("/api/v1/proposals", json={"client_id": str(client.id), "title": "T", "msa_template": "none", "offering_key": "data_pipelines"})
    assert resp.status_code == 200, resp.text
    body = http.get(f"/api/v1/proposals/{resp.json()['id']}/quote").json()
    assert [ln["name"] for ln in body["lines"]] == ["Monitoring"]
    assert body["lines"][0]["quantity"] == 2 and body["lines"][0]["scope_ref"] == "Prod only"
    plain = http.post("/api/v1/proposals", json={"client_id": str(client.id), "title": "No offering", "msa_template": "none"})
    assert http.get(f"/api/v1/proposals/{plain.json()['id']}/quote").json()["lines"] == []


def test_apply_offering_route_is_idempotent(db_session):
    http = TestClient(app)
    offering_with_required_item(http)
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.commit()
    created = http.post("/api/v1/proposals", json={"client_id": str(client.id), "title": "T", "msa_template": "none", "offering_key": "data_pipelines"}).json()
    url = f"/api/v1/proposals/{created['id']}/quote"
    http.delete(f"{url}/lines/{http.get(url).json()['lines'][0]['id']}")
    assert http.get(url).json()["lines"] == []
    again = http.post(f"{url}/apply-offering")
    assert again.status_code == 200 and [ln["name"] for ln in again.json()["lines"]] == ["Monitoring"]
    assert len(http.post(f"{url}/apply-offering").json()["lines"]) == 1


ANSWERS_BUSY = "Your answers are being put into the proposal. Change prices and terms when that is done, in a few minutes."


def _quote_writes(http, url, line_id):
    return {
        "add": lambda: http.post(f"{url}/lines", json=adhoc(name="Added")),
        "patch": lambda: http.patch(f"{url}/lines/{line_id}", json={"quantity": 9}),
        "delete": lambda: http.delete(f"{url}/lines/{line_id}"),
        "order": lambda: http.put(f"{url}/lines/order", json={"line_ids": [line_id]}),
        "terms": lambda: http.put(f"{url}/terms", json={"term_months": 24}),
        "apply-offering": lambda: http.post(f"{url}/apply-offering"),
    }


def test_quote_writes_go_through_while_the_review_runs(quote_api):
    """17-54: the automatic review holds nobody up. Only a pass that writes the draft from a person's answers holds prices."""
    from uuid import uuid4

    from app.models.adversarial import ReviewAnswerPass, ReviewPanel, ReviewRound
    from app.services.adversarial.service import review_in_progress
    from app.services.proposal_writer_service import _latest_writer_run

    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    line_id = http.post(f"{url}/lines", json=adhoc()).json()["id"]
    run = _latest_writer_run(s, proposal.id)
    panel = ReviewPanel(proposal_id=proposal.id, base_run_id=run.id, status="running",
                        config_json="{}", request_json="{}", baseline_hash="x")
    s.add(panel)
    s.commit()
    assert review_in_progress(s, proposal.id)
    results = {name: write() for name, write in _quote_writes(http, url, line_id).items()}
    assert results["add"].status_code == 201 and results["patch"].status_code == 200, results["patch"].text
    assert results["delete"].status_code == 204 and results["terms"].status_code == 200
    assert results["apply-offering"].json().get("detail") != ANSWERS_BUSY

    line_id = http.post(f"{url}/lines", json=adhoc(name="Held")).json()["id"]
    before = http.get(url).json()
    round_ = ReviewRound(panel_id=panel.id, number=1, revision_id=str(run.id), packet_json="{}", packet_hash="x", content_hash="x",
                         draft_json="{}", expected_jobs=0)
    s.add(round_)
    s.flush()
    s.add(ReviewAnswerPass(panel_id=panel.id, round_id=round_.id, proposal_id=proposal.id, base_run_id=run.id, answers_json="{}",
                           pass_key=str(uuid4())) if "pass_key" in ReviewAnswerPass.model_fields else
          ReviewAnswerPass(panel_id=panel.id, round_id=round_.id, proposal_id=proposal.id, base_run_id=run.id, answers_json="{}"))
    panel.status = "completed"
    s.add(panel)
    s.commit()
    for name, write in _quote_writes(http, url, line_id).items():
        resp = write()
        assert resp.status_code == 409 and resp.json()["detail"] == ANSWERS_BUSY, (name, resp.text)
    assert http.get(url).json() == before  # nothing changed
    frozen = http.post(f"{url}/versions", json={"reason": "manual"})
    assert frozen.status_code == 201, frozen.text


def test_quote_writes_work_with_no_review(quote_api):
    http, s, proposal, url = quote_api
    seed_draft(s, proposal)
    line_id = http.post(f"{url}/lines", json=adhoc()).json()["id"]
    writes = _quote_writes(http, url, line_id)
    assert writes["patch"]().status_code == 200 and writes["order"]().status_code == 200
    assert writes["terms"]().status_code == 200 and writes["delete"]().status_code == 204


def test_lines_sharing_a_position_keep_a_stable_order(quote_api):
    from app.services import quote

    http, s, proposal, url = quote_api
    first = http.post(f"{url}/lines", json=adhoc(name="First", position=0)).json()
    second = http.post(f"{url}/lines", json=adhoc(name="Second", position=0)).json()
    assert first["position"] == second["position"] == 0
    hashes = set()
    for _ in range(3):
        assert [ln["name"] for ln in http.get(url).json()["lines"]] == ["First", "Second"]
        s.expire_all()
        fresh = s.get(Proposal, proposal.id)
        assert [str(ln.id) for ln in fresh.quote_lines] == [first["id"], second["id"]]
        hashes.add(quote.frozen_content(fresh, None, None)[1])
    assert len(hashes) == 1
