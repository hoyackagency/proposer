"""FB-32 (Phase 12 plan 05): the preview HTML cache, its fingerprint and the warm-up after writes."""

import json
import os
import time
from pathlib import Path
from uuid import uuid4

import pytest

import app.services.document_service as docs
from app.core.config import get_settings
from app.models import AgentRun, Client, Proposal
from app.models.visual import ProposalVisualSlot
from app.services import charts, preview_cache
from app.services.engine_runs import service
from tests.settings_fixtures import ACME, GLOBEX, with_commercial
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401, F811


@pytest.fixture
def renders(monkeypatch):
    """Counts the real render_preview_html calls the cache makes."""
    calls = []
    real = docs.render_preview_html

    def spy(session, proposal_id, *args, **kwargs):
        calls.append((proposal_id, args, kwargs))
        return real(session, proposal_id, *args, **kwargs)

    monkeypatch.setattr(docs, "render_preview_html", spy)
    return calls


def _writer_run(s, proposal, text="first") -> AgentRun:
    run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="completed",
                   output_json=json.dumps({"executive_summary": text}))
    s.add(run)
    s.commit()
    return run


def _other_row(run, current: str) -> str:
    return next(r["row_id"] for r in run.outputs["client"]["menu"]
                if r["row_id"] != current and r.get("priced") and r.get("selectable") is not False)


def test_fingerprint_is_stable_and_follows_every_input(offered, bound, fake_render) -> None:
    s, proposal, run, _tmp = offered
    http = bound[0]
    seen = set()

    def changed(label: str) -> None:
        s.expire_all()
        value = preview_cache.fingerprint(s, proposal.id, "url")
        assert value not in seen, f"the fingerprint did not change after: {label}"
        seen.add(value)

    first = preview_cache.fingerprint(s, proposal.id, "url")
    assert preview_cache.fingerprint(s, proposal.id, "url") == first  # nothing changed: stable
    seen.add(first)

    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"title": "LMI renewed"}).status_code == 200
    changed("proposal PATCH")
    assert http.patch(f"/api/v1/clients/{proposal.client_id}", json={"company_name": "LMI Holdings"}).status_code == 200
    changed("client rename")
    latest = _writer_run(s, proposal, "new draft")
    changed("a new writer draft")
    latest.output_json = json.dumps({"executive_summary": "edited in place"})
    s.add(latest)
    s.commit()
    changed("an edited writer draft")
    line = {"name": "Firewall", "kind": "physical_good", "billing": "one_time", "unit_price": 499.99, "quantity": 3,
            "scope_ref": "Edge firewalls"}
    assert http.post(f"/api/v1/proposals/{proposal.id}/quote/lines", json=line).status_code == 201
    changed("a quote line added")
    assert http.put(f"/api/v1/proposals/{proposal.id}/quote/terms",
                    json={"deposit_basis": "one_time_percent"}).status_code == 200
    changed("a quote terms change")
    with_commercial(s, None, validity_days=17)
    changed("a settings group write")
    s.add(ProposalVisualSlot(proposal_id=proposal.id, slot="cover", approved_candidate_id=uuid4(), picked_by="owner"))
    s.commit()
    changed("a visual approval")
    s.refresh(proposal)
    service.set_offer(s, proposal.id, run.id, _other_row(run, proposal.engine_offer["row_id"]))
    changed("an engine offer change")

    final = preview_cache.fingerprint(s, proposal.id, "url")
    assert preview_cache.fingerprint(s, proposal.id, "url") == final
    assert preview_cache.fingerprint(s, proposal.id, "data") != final  # the fonts mode is part of it


def test_fingerprint_names_its_sources() -> None:
    doc = preview_cache.__doc__
    for source in ("proposal", "client", "qarecord", "pricingmodel", "agentrun", "engine_run", "quote_line",
                   "quote_version", "proposal_visual_slot", "proposal_visual_candidate", "proposal_visual_request",
                   "org_settings", "RENDER_VERSION", "STATIC_VERSION", "fonts"):
        assert source in doc


def test_second_preview_is_served_from_the_cache(offered, fake_render, renders) -> None:
    s, proposal, _run, _tmp = offered
    html, etag, state = preview_cache.preview_html(s, proposal.id, "url")
    assert state == "miss" and len(renders) == 1 and "<html" in html.lower()
    again, etag_again, state_again = preview_cache.preview_html(s, proposal.id, "url")
    assert (again, etag_again, state_again) == (html, etag, "hit") and len(renders) == 1
    assert etag.startswith('"') and etag.endswith('"')


def test_an_entry_older_than_the_ttl_is_rendered_again_as_stale(offered, fake_render, renders, monkeypatch) -> None:
    s, proposal, _run, _tmp = offered
    monkeypatch.setattr(get_settings(), "preview_cache_ttl_seconds", 60)
    preview_cache.preview_html(s, proposal.id, "url")
    [entry] = list(preview_cache.cache_root().rglob("*.html"))
    old = time.time() - 120
    os.utime(entry, (old, old))
    _html, _etag, state = preview_cache.preview_html(s, proposal.id, "url")
    assert state == "stale" and len(renders) == 2
    assert preview_cache.preview_html(s, proposal.id, "url")[2] == "hit" and len(renders) == 2


def test_a_change_is_a_miss_not_a_hit(offered, fake_render, renders) -> None:
    s, proposal, _run, _tmp = offered
    preview_cache.preview_html(s, proposal.id, "url")
    proposal.title = "Another title"
    s.add(proposal)
    s.commit()
    html, _etag, state = preview_cache.preview_html(s, proposal.id, "url")
    assert state == "miss" and len(renders) == 2 and "Another title" in html


def test_a_chart_that_failed_to_draw_is_never_cached(offered, monkeypatch, renders) -> None:
    s, proposal, _run, _tmp = offered

    def broken(spec, cache_dir=None):
        raise RuntimeError("chromium crashed")

    monkeypatch.setattr(charts.render, "render_chart", broken)
    assert preview_cache.preview_html(s, proposal.id, "url")[2] == "miss"
    assert preview_cache.preview_html(s, proposal.id, "url")[2] == "miss" and len(renders) == 2
    assert not list(preview_cache.cache_root().rglob("*.html"))


def test_at_most_three_entries_per_proposal(offered, fake_render) -> None:
    s, proposal, _run, _tmp = offered
    for index in range(5):
        proposal.title = f"Title {index}"
        s.add(proposal)
        s.commit()
        preview_cache.preview_html(s, proposal.id, "url")
        time.sleep(0.01)
    assert len(list(preview_cache.cache_root().rglob("*.html"))) == 3


def _org_proposal(s, organization_id) -> Proposal:
    client = Client(company_name=f"Client of {organization_id}", organization_id=organization_id)
    s.add(client)
    s.commit()
    proposal = Proposal(client_id=client.id, title="Same title", organization_id=organization_id)
    s.add(proposal)
    s.commit()
    s.refresh(proposal)
    return proposal


def test_two_organizations_never_share_a_directory(db_session) -> None:
    acme, globex = _org_proposal(db_session, ACME), _org_proposal(db_session, GLOBEX)
    preview_cache.preview_html(db_session, acme.id, "url")
    preview_cache.preview_html(db_session, globex.id, "url")
    root = preview_cache.cache_root()
    [acme_entry] = list((root / str(ACME)).rglob("*.html"))
    [globex_entry] = list((root / str(GLOBEX)).rglob("*.html"))
    assert acme_entry.parent == root / str(ACME) / str(acme.id)
    assert globex_entry.parent == root / str(GLOBEX) / str(globex.id)
    assert preview_cache.entry_path(ACME, acme.id, "f" * 64).parent != preview_cache.entry_path(GLOBEX, acme.id, "f" * 64).parent


def test_the_cache_lives_under_the_configured_directory(offered, fake_render) -> None:
    s, proposal, _run, _tmp = offered
    preview_cache.preview_html(s, proposal.id, "url")
    configured = get_settings().preview_cache_dir
    assert configured and Path(configured) == preview_cache.cache_root()
    from app.core.config import Settings

    assert Settings.model_fields["preview_cache_ttl_seconds"].default == 1800
    assert Settings.model_fields["preview_warmup_enabled"].default is True
