import json

import pytest

from app.models import AgentRun
from app.schemas.proposal_writer import ProposalDraftUpdate, ProposalSectionRegenerateRequest
from app.services import proposal_writer_service as pws
from app.services.engine_runs import service
from tests.engine_run_fixtures import synthetic_input
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401

RUNNING = "an automatic review or draft is in progress; wait until it finishes before changing the engine offer"
FROM_OFFER = "pricing comes from the engine offer; change the offer instead"


def _running(monkeypatch, terminal=False) -> None:
    import app.services.adversarial.dispatch as dispatch

    monkeypatch.setattr(dispatch, "automatic_result", lambda *a, **k: {"status": "running", "terminal": terminal})


# --- 1. no offer change during a running review ---
def test_offer_changes_are_refused_while_a_review_runs(offered, monkeypatch) -> None:
    from app.services.engine_pricing import ConflictError

    s, proposal, run, _ = offered
    _running(monkeypatch)
    for call in (
        lambda: service.adopt(s, proposal.id, run.id),
        lambda: service.set_offer(s, proposal.id, run.id, "R1@30"),
        lambda: service.clear_offer(s, proposal.id),
    ):
        with pytest.raises(ConflictError, match="automatic review or draft is in progress"):
            call()
    s.refresh(proposal)
    assert proposal.engine_offer == {"run_id": str(run.id), "row_id": "R2@30"}
    service.create_run(s, proposal.id, synthetic_input(resources_max=3))  # creating a run does not change the offer


def test_offer_changes_are_allowed_once_the_review_is_terminal_or_absent(offered, monkeypatch) -> None:
    s, proposal, run, _ = offered
    assert service.set_offer(s, proposal.id, run.id, "R1@30")["row_id"] == "R1@30"  # no review at all
    _running(monkeypatch, terminal=True)
    assert service.clear_offer(s, proposal.id) == {"offer": None}


def test_routes_return_409_during_a_review(offered, monkeypatch) -> None:
    s, proposal, run, _ = offered
    from fastapi.testclient import TestClient

    from app.main import app

    http = TestClient(app)
    from app.core.db import get_session

    app.dependency_overrides[get_session] = lambda: s
    try:
        _running(monkeypatch)
        base = f"/api/v1/proposals/{proposal.id}"
        for response in (
            http.post(f"{base}/engine-runs/{run.id}/adopt"),
            http.put(f"{base}/engine-offer", json={"run_id": str(run.id), "row_id": "R1@30"}),
            http.delete(f"{base}/engine-offer"),
        ):
            assert response.status_code == 409 and response.json()["detail"] == RUNNING
    finally:
        app.dependency_overrides.clear()


# --- 2. pricing edits on engine-priced drafts ---
def _store(s, proposal) -> None:
    import app.services.document_service as docs

    draft = docs.latest_proposal_draft(s, proposal.id)  # the bound fixture's draft
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", output_json=draft.model_dump_json(), input_json="{}"))
    s.commit()


@pytest.fixture
def stored(offered, monkeypatch):
    s, proposal, run, _ = offered
    _store(s, proposal)
    return s, proposal, run


def test_pricing_edit_is_refused_when_engine_priced(stored) -> None:
    from app.services.engine_pricing import ConflictError

    s, proposal, _ = stored
    with pytest.raises(ConflictError, match=FROM_OFFER):
        pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing="new pricing"))
    updated = pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(executive_summary="edited", milestone_scope={"M1": "Builds."}))
    assert json.loads(updated.output_json)["executive_summary"] == "edited"


def test_unchanged_pricing_with_other_edits_is_saved(stored) -> None:
    s, proposal, _ = stored
    same = json.loads(pws._latest_writer_run(s, proposal.id).output_json)["pricing"]
    updated = pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing=same, executive_summary="edited again"))
    assert json.loads(updated.output_json)["executive_summary"] == "edited again"


def test_pricing_section_regeneration_is_refused_when_engine_priced(stored) -> None:
    from app.services.engine_pricing import ConflictError

    s, proposal, _ = stored
    with pytest.raises(ConflictError, match=FROM_OFFER):
        pws.regenerate_proposal_section(s, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))


def test_pricing_edit_is_allowed_without_an_offer(bound) -> None:
    http, s, proposal, draft, tmp_path = bound
    _store(s, proposal)
    updated = pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing="new pricing"))
    assert json.loads(updated.output_json)["pricing"] == "new pricing"


def test_pricing_edit_route_returns_409(stored) -> None:
    from fastapi.testclient import TestClient

    from app.core.db import get_session
    from app.main import app

    s, proposal, _ = stored
    app.dependency_overrides[get_session] = lambda: s
    try:
        http = TestClient(app)
        # openapi() lists every path across FastAPI versions (newer releases nest routers in app.routes).
        paths = [p for p in app.openapi()["paths"] if p.endswith("/draft")]
        path = next(p for p in paths if "{proposal_id}" in p).replace("{proposal_id}", str(proposal.id))
        response = http.patch(path, json={"pricing": "x"})
        assert response.status_code == 409 and response.json()["detail"] == FROM_OFFER
        regen = http.post(path + "/regenerate-section", json={"section_key": "pricing"})
        assert regen.status_code == 409 and regen.json()["detail"] == FROM_OFFER
    finally:
        app.dependency_overrides.clear()


# --- Gov: price_cost edits ---
def test_gov_price_cost_edit_is_refused_when_engine_priced(session, monkeypatch) -> None:
    from app.schemas.gov import GovDraftUpdate
    from app.services.engine_pricing import ConflictError
    from tests.test_engine_pricing_gov import offer
    from tests.test_gov import generate, seed

    proposal = seed(session, context=False)
    offer(session, proposal)
    run, draft = generate(session, proposal)
    sections = [s.model_copy(update={"content": s.content + " edited"}) if s.id == "price_cost" else s for s in draft.sections]
    with pytest.raises(ConflictError, match=FROM_OFFER):
        pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=sections))
    untouched = pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections, milestone_scope={"M1": "Builds."}))
    assert untouched.status


from tests.test_gov import session  # noqa: E402,F401
