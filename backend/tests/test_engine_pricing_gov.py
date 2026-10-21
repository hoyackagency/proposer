import json
from decimal import Decimal

import pytest

import app.services.document_service as docs
from app.services.document_profiles import GOV_BY_ID
from app.services.engine_runs import service
from tests.engine_run_fixtures import offer_view, synthetic_input
from tests.test_gov import acme_context, generate, seed, session  # noqa: F401


def offer(db, proposal, row_id="R2@30"):
    run = service.create_run(db, proposal.id, synthetic_input(resources_max=3))
    service.adopt(db, proposal.id, run.id)
    service.set_offer(db, proposal.id, run.id, row_id)
    db.refresh(proposal)
    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == row_id)
    return run, f"${Decimal(row['fee']):,.2f}"


def test_gov_export_prices_from_the_offer(session, tmp_path) -> None:
    proposal = seed(session, context=False)
    generate(session, proposal)
    run, total = offer(session, proposal)
    text = open(tmp_path / "out" / docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "out").storage_key, encoding="utf-8").read()
    assert total in text and "Pricing Summary" in text and "| M1 |" in text


def test_gov_writer_records_engine_pricing(session) -> None:
    proposal = seed(session, context=False)
    run, total = offer(session, proposal)
    _, draft = generate(session, proposal)
    assert draft.pricing_source == f"engine:{run.id}" and draft.pricing_snapshot["engine_offer"]["row_id"] == "R2@30"
    price = next(s for s in draft.sections if s.id == "price_cost")
    assert total in price.content


def test_gov_offer_with_explicit_price_items_is_refused(session) -> None:
    proposal = seed(session)
    context = acme_context().model_dump()
    context["price_items"] = [{"item_id": "CLIN 0001", "description": "Acme pilot", "period": "Base period"}]
    proposal.bid_context_json = json.dumps(context); session.add(proposal); session.commit()
    offer(session, proposal)
    with pytest.raises(ValueError, match="engine offer"):
        generate(session, proposal)


def test_gov_rows_match_the_price_columns() -> None:
    from app.services import engine_pricing_render as render
    columns = list(GOV_BY_ID["price_cost"].columns)
    rows = render.gov_rows(offer_view(), {}, columns)
    assert rows and all(list(r) == columns and all(isinstance(v, str) for v in r.values()) for r in rows)


def test_gov_without_offer_is_unchanged(session) -> None:
    proposal = seed(session)
    _, draft = generate(session, proposal)
    assert draft.pricing_source and not draft.pricing_source.startswith("engine:")
    assert "engine_offer" not in draft.pricing_snapshot


def _price_text(session, proposal, tmp_path):
    text = open(tmp_path / "out" / docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "out").storage_key, encoding="utf-8").read()
    return text


def test_planning_and_thunderstaff_gov_drafts_keep_their_price_table(session, tmp_path) -> None:
    from app.services import engine_pricing
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    offer(session, proposal)
    for variant in ("planning_fixed", "thunderstaff_subscription"):
        d = draft.model_copy(update={"commercial_variant": variant})
        assert engine_pricing.bind_gov(session, proposal, d) is d
    assert engine_pricing.bind_gov(session, proposal, draft) is not draft


def test_price_items_added_after_the_offer_conflict(session, tmp_path) -> None:
    from app.services import engine_pricing
    proposal = seed(session)
    context = acme_context().model_dump()
    context["price_items"] = [{"item_id": "CLIN 0001", "description": "Acme pilot", "period": "Base period"}]
    _, draft = generate(session, proposal)
    offer(session, proposal)
    proposal.bid_context_json = json.dumps(context); session.add(proposal); session.commit()
    view, reason = engine_pricing.offer_status(session, proposal)
    assert view is None and "explicit price items conflict" in reason
    assert engine_pricing.bind_gov(session, proposal, draft) is draft
    assert "Pricing Summary" not in _price_text(session, proposal, tmp_path)


def test_gov_rows_tie_quantity_times_unit_price_to_the_amount() -> None:
    import re

    from app.services import engine_pricing_render as render

    def number(text: str) -> Decimal:
        return Decimal(re.sub(r"[^\d.]", "", text))

    view = offer_view("R2@30")  # two specialists: the amounts include the coordination allowance
    assert view.row["resources"] > 1
    rows = render.gov_rows(view, {}, list(GOV_BY_ID["price_cost"].columns))
    for row, m in zip(rows, view.milestones):
        assert row["Quantity / unit"] == "1 milestone"
        assert number(row["Quantity / unit"]) * number(row["Rate / unit price"]) == number(row["Amount"])
        assert number(row["Amount"]) == Decimal(view.row["milestone_amounts"][m["id"]])
        assert row["Assumptions"] == f"{render.hours(m['hours'])} estimated hours"
    assert sum(number(r["Amount"]) for r in rows) == Decimal(view.row["fee"])


def test_gov_review_packet_carries_the_engine_fee(session) -> None:
    from app.services.adversarial.packet import build_packet, digest
    from app.services.proposal_writer_service import _latest_writer_run

    proposal = seed(session, context=False)
    generate(session, proposal)  # written without an offer: the stored price section is not the engine's
    raw = json.loads(_latest_writer_run(session, proposal.id).output_json)
    run, total = offer(session, proposal)
    packet = build_packet(session, proposal, raw, "rev")
    assert total in packet["documents"][0]["text"] and packet["documents"][0]["version"] == digest(raw)
