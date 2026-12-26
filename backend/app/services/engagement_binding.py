"""Render-time binding of the engagement schedule and its charts on a standard draft (WS12).

Called after `engine_pricing.bind_standard`. The engine path (a usable offer) builds the schedule from the offer view
and adds the `investment` chart to the engine charts; the model path builds it from the writer's pricing model, puts
the `phases` and `hours` markers after the milestone table in Pricing and renders the schedule charts. The stored
draft is never changed: markers, images and the schedule exist only on the returned copy.
"""

import logging

from app.services.engine_pricing_render import chart_marker

log = logging.getLogger("app.engagement")
PRICING_KINDS = ("phases", "hours", "uncertainty_cone")  # the schedule charts that sit in Pricing; investment sits on the glance page


def _is_table_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.endswith("|")


def insert_markers(pricing: str, kinds: tuple[str, ...]) -> str:
    """The pricing text with one marker per kind at the first blank line after its first markdown table, else at the end."""
    if not kinds:
        return pricing
    block = "\n\n".join(chart_marker(kind) for kind in kinds)
    lines = pricing.split("\n")
    start = next((i for i, line in enumerate(lines) if _is_table_row(line)), None)
    if start is not None:
        end = start
        while end < len(lines) and _is_table_row(lines[end]):
            end += 1
        if end < len(lines) and not lines[end].strip():
            return "\n".join(lines[:end] + ["", block] + lines[end:])
    return pricing.rstrip("\n") + "\n\n" + block


def _bind_typed(proposal, draft, start):
    """A draft whose prices a person typed has no hours and so no schedule: its glance page lists the items. Proposals
    from before the new graphs keep the document they had."""
    from app.services import quote
    from app.services.charts import choices
    from app.services.engine_pricing_render import day

    begins = f"Work starts on {day(start.isoformat())}." if start is not None else None
    update = {"pricing": f"{draft.pricing.rstrip()}\n\n{begins}"} if begins else {}
    glance = quote.glance(proposal, draft) if choices.new_drawings(proposal) else None
    if glance is not None:
        update["engagement"] = {"schedule": None, "terms_text": None, "typed": "\n\n".join(p for p in (glance, begins) if p)}
    return draft.model_copy(update=update) if update else draft


def bind(session, proposal, draft, *, charts: bool, mask=None):
    """The draft with its engagement schedule (and, with charts=True, the schedule charts); Gov, Planning and
    retired-variant drafts, and drafts whose schedule is degenerate, come back as the same object."""
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import charts as chart_service
    from app.services import defaults_snapshot, engagement
    from app.services.charts import choices, ranges
    from app.services.company_profile import get_profile
    from app.services.commercial import draft_types_prices
    from app.services.engine_pricing import engine_offer_view, payment_terms_text, standard_template
    from app.services.estimates import store
    from app.services.proposal_writer_service import _structured_payment_terms

    if not isinstance(draft, ProposalDraft) or not standard_template(session, proposal, draft):
        return draft
    # An advisory block purchases time, not the writer's estimated delivery phases.
    # Its confirmed offer supplies these graphs without a schedule or invoice forecast.
    from app.services.charts.advisory import specs as advisory_specs

    block_specs = advisory_specs(draft)
    if block_specs is not None:
        if not charts or "advisory" not in (choices.graphs_of(proposal) or ["advisory"]) or not chart_service.wanted(session, proposal, draft):
            return draft
        images, omitted = {}, []
        masked = []
        for spec in block_specs:   # masks run here, in the request thread; only the drawing goes to the pool (FB-32)
            try:
                masked.append(chart_service.masked_spec(spec, mask))
            except Exception:
                log.warning('advisory chart %s failed', spec['kind'], exc_info=True)
                omitted.append((spec['kind'], 'the advisory chart could not be drawn'))
        for spec, result in zip(masked, chart_service.render.render_many(masked)):
            if not isinstance(result, BaseException):   # render_many returns the image or the exception, per spec
                images[spec['kind']] = result
            else:
                log.warning('advisory chart %s failed', spec['kind'], exc_info=result)
                omitted.append((spec['kind'], 'the advisory chart could not be drawn'))
        return draft.model_copy(update={
            'engine_charts': {'images': images, 'omitted': omitted},
            'pricing': insert_markers(draft.pricing, tuple(images)),
        })
    terms, pricing_caption = engagement.resolve_schedule_terms_and_caption(proposal, get_profile(session, proposal.organization_id), draft)
    view = engine_offer_view(session, proposal)
    if view is not None:
        basis, schedule = "engine", engagement.from_offer_view(view, terms)
    elif draft.pricing_model is not None:
        model, start = draft.pricing_model, store.start_date(session, proposal)
        if start is not None:
            model = model.model_copy(update={"start_date": start, "start_date_assumed": False})
        basis, schedule = "model", engagement.from_pricing_model(model, terms)
        days = defaults_snapshot.invoice_days(proposal)  # none: a proposal from before the choice keeps its invoice days
        if schedule is not None:  # in words too: a page without dates prints them, and so do the part months of a fixed fee
            schedule = engagement.with_invoice_rule(schedule, days)
        if schedule is not None and start is not None:
            schedule = engagement.dated(schedule, start, days)
            draft = draft.model_copy(update={"pricing": engagement.with_dates(draft.pricing, schedule, draft.pricing_model.start_date)})
    else:
        basis, schedule = "model", None
    if schedule is None and draft_types_prices(draft):
        return _bind_typed(proposal, draft, store.start_date(session, proposal))
    if schedule is None:
        log.info("engagement schedule is degenerate for proposal %s; no glance page or schedule charts", proposal.id)
        return draft
    # The glance page's terms caption uses the words Pricing prints: the engine Pricing's terms on the engine basis; on
    # the model basis Pricing's own paragraph when the terms were read from it, else the resolved terms (None there
    # means no payment table). A draft that hides its prices prints no terms: they speak of a price.
    printed_terms = engagement.pricing_terms_paragraph(engagement.with_plan_pace(draft.pricing, draft.pricing_model))
    if basis == "engine":
        terms_text = payment_terms_text(session, proposal)
    elif schedule.prices_hidden:
        terms_text = None
    else:
        terms_text = pricing_caption or (_structured_payment_terms(terms) if terms else None)
        if terms_text and engagement.MONTHLY_WORDS not in (printed_terms or ""):  # a draft from before the short wording keeps its own
            terms_text = engagement.terms_words_for_plan(terms_text, draft.pricing_model)
    update: dict = {"engagement": {"schedule": schedule, "terms_text": terms_text}}
    if terms_text and printed_terms and " ".join(printed_terms.split()) == " ".join(terms_text.split()):
        # Legacy drafts sometimes repeat the complete Pricing terms as a scope
        # bullet, which Exhibit A then repeats again. Remove only that exact
        # duplicate on this render copy; retain every distinct scope condition.
        canonical_terms = " ".join(terms_text.split())

        def repeats_terms(item: str) -> bool:
            words = " ".join(item.split())  # the writer was given the monthly wording, also when Pricing prints one invoice
            return words == canonical_terms or (
                basis == "model" and engagement.terms_words_for_plan(words, draft.pricing_model) == canonical_terms)

        update["scope_limitations"] = [item for item in draft.scope_limitations if not repeats_terms(item)]
    if charts and chart_service.wanted(session, proposal, draft):
        from app.services.document_service import glance_wanted

        kinds = tuple(k for k in chart_service.kinds_for(basis, schedule) if k in chart_service.data.SCHEDULE_KINDS
                      and choices.allows(proposal, k)
                      and (k != "investment" or glance_wanted(proposal, draft)))  # investment prints only on the glance page
        if basis == "model" and choices.allows(proposal, "uncertainty_cone"):  # the engine path draws its own, in Pricing
            kinds += ("uncertainty_cone",)
        resolved = chart_service.resolve(schedule=schedule, kinds=kinds, mask=mask, cone=lambda: ranges.for_proposal(
            session, proposal, None, terms=terms, prices_hidden=schedule.prices_hidden))
        base = draft.engine_charts or {"images": {}, "omitted": []}
        update["engine_charts"] = {"images": {**base["images"], **resolved["images"]},
                                   "omitted": [*base["omitted"], *resolved["omitted"]]}
        if basis == "model":
            update["pricing"] = insert_markers(draft.pricing, tuple(k for k in PRICING_KINDS if k in resolved["images"]))
    if basis == "model":  # last: the exact duplicate above is found by the words as they were written
        update["pricing"] = engagement.fee_words_for_days(update.get("pricing", draft.pricing), terms, defaults_snapshot.invoice_days(proposal))
    return draft.model_copy(update=update)
