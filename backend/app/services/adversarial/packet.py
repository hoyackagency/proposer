"""Freeze the same complete rendered package and source records for every reviewer."""

import bisect
import hashlib
import json
import re
from pathlib import Path
from uuid import UUID
from pydantic import ValidationError
from sqlmodel import Session, func, select
from app.models.client import CLIENT_INTERNAL_FIELDS
from app.models import (
    AgentRun,
    Campaign,
    Client,
    PricingModel,
    Proposal,
    Transcript,
)
from app.schemas.proposal_writer import PricingCostModel
from app.services.commercial import draft_hides_prices, draft_types_prices
from app.services.estimates.store import prices as only_prices
from app.services.document_profiles import parse_draft
from app.services.engagement import as_stated
from app.services.settings_store import get_org_settings


# What the reviewers are told, beside the evidence, when the reviewed draft hides its prices (a rate of 0).
PRICES_HIDDEN_NOTE = (
    "The owner has chosen not to show prices for this work. A missing price, rate or total is intended and is not a "
    "finding. Report any price stated for it."
)
PRICES_TYPED_NOTE = (
    "The firm set these prices itself. You may say that an item and the scope do not match. "
    "Do not propose another amount or hours, and do not report missing hours, rates or totals."
)
# What a hidden cost model still says: scope, hours and dates. Its zeros are not prices, its stored terms may hold a real
# fee, so only the named fields are passed on and a money field added later stays out.
_HOURS_FIELDS = (
    "pricing_method", "prices_hidden", "milestones", "total_hours", "recommended_weekly_hours", "timeline_weeks",
    "term_months", "deferred_items", "start_date", "start_date_assumed", "blackouts", "faster_option", "engagement_term",
    "client_dates",
)
_MILESTONE_HOURS_FIELDS = ("milestone", "scope", "tasks", "hours", "notes", "start_week", "end_week", "blackout_safe")
_CAMPAIGN_PRICE_FIELDS = frozenset({"default_billing_rate", "pricing_schema_json", "thunderstaff_defaults_json"})


def hides_prices(raw: dict) -> bool:
    """draft_hides_prices for a stored draft's JSON: the marker only, never a total of 0."""
    model = raw.get("pricing_model")
    return isinstance(model, dict) and model.get("prices_hidden") is True


def with_stated_pace(model: dict) -> dict:
    """The cost model with the pace the document states; the stored one is the most worked in a week."""
    try:
        stated = as_stated(PricingCostModel.model_validate(model))
    except ValidationError:
        return model
    return {**model, "recommended_weekly_hours": stated.recommended_weekly_hours, "weekly_burn": stated.weekly_burn}


def hours_only(model: dict) -> dict:
    """A hidden draft's cost model without its money fields."""
    kept = {key: model[key] for key in _HOURS_FIELDS if key in model}
    kept["milestones"] = [{key: m[key] for key in _MILESTONE_HOURS_FIELDS if key in m} for m in model.get("milestones") or []]
    return kept


def campaign_without_prices(campaign: Campaign) -> dict:
    """The campaign's fields without its rate, its price settings or the amounts of its default pricing table."""
    data = campaign.model_dump(mode="json", exclude=set(_CAMPAIGN_PRICE_FIELDS))
    try:
        rows = json.loads(data["default_pricing_table_json"] or "[]")
    except ValueError:
        rows = []
    data["default_pricing_table_json"] = canonical([
        {key: row[key] for key in _MILESTONE_HOURS_FIELDS if key in row}
        for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)
    ])
    return data


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def document(document_id, kind, text, version="1"):
    return dict(
        document_id=document_id,
        version=str(version),
        kind=kind,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def proposal_binding(proposal: Proposal) -> dict:
    """Proposal settings that bind a review. The engine offer itself is left out; its effect on the review is
    through the rendered proposal, which carries the bound engine pricing (WS3c), so an offer change that
    changes the client's figures changes the packet hash."""
    from app.services.company_profile import prepared_by

    binding = proposal.model_dump(mode="json", exclude={
        "updated_at", "status", "created_at", "engine_offer_json", "include_charts", "include_glance", "include_visuals",
        "source_backed", "document_profile", "planning_document_kinds_json", "bidding_methodology", "max_block_hours",
        "offering_id", "review_gate", "quote_terms_json", "organization_id", "membership_id", "defaults_snapshot",
        "owner_membership_id", "validity_mode", "offer_json", "acceptance_json",
    })
    # The name the cover prints is the company profile's; the row's own column is legacy. The key stays, so the binding of
    # every proposal whose column holds the profile's name (all but a hand-edited row) hashes as it did.
    binding["prepared_by"] = prepared_by(proposal)
    return binding


def _revision_run(session: Session, revision_id: str) -> AgentRun | None:
    try:
        return session.get(AgentRun, UUID(str(revision_id)))
    except (TypeError, ValueError):
        return None


def _draft_date(session: Session, proposal: Proposal, revision_id: str):
    """A stable date for the rendered package: the reviewed run's creation time, never the
    wall clock, so the content hash survives a review that crosses midnight."""
    run = _revision_run(session, revision_id)
    if run is not None and run.created_at:
        return run.created_at
    return proposal.created_at


def engine_offer_evidence(view) -> dict:
    """The engine offer's client-facing figures, as the review's calculator evidence. Built from the OfferView
    field by field so no internal engine value can reach a reviewer."""
    from app.services.engine_pricing_render import hours, money, team
    from app.services.identity import vendor_text

    row = view.row
    effort_hours = {}
    for percentile in (50, 70, 80):
        label = f"P{percentile}"
        if percentile == view.priced_percentile:
            label = f"P{percentile} (modeled, priced)" if view.phase3 else "P70 (priced)"
        effort_hours[label] = hours(view.hours[f"P{percentile}"])
    if view.own_method is not None:  # the firm's own allowance: no percentile of anything
        effort_hours = {"expected": hours(view.hours["P50"]), "priced": hours(view.hours[f"P{view.priced_percentile}"])}
    evidence = {
        "source": vendor_text("Hoyack estimating engine offer (adopted run)", attributive=True),
        "team": team(row["resources"], row["pace"]),
        "rate_per_hour": money(row["unit"]),
        "billed_hours": hours(row["billed_hours"]),
        "total_price": money(row["fee"]),
        "estimated_effort_hours": effort_hours,
        "milestones": [_milestone_evidence(m, row) for m in view.milestones],
        "payment_schedule": [{"milestone": i["milestone"], "advance_at_start": money(i["advance"]),
                              "balance_on_acceptance": money(i["balance"])} for i in row["invoices"]],
        "start_date": view.start_date,
        "estimated_completion": row["end_date"],
        "milestone_completion_dates": [{"milestone": d["id"], "end_date": d["end_date"]} for d in view.milestone_dates],
        "alternatives": [{"team": team(r["resources"], r["pace"]), "total_price": money(r["fee"]),
                          "estimated_completion": r["end_date"]} for r in view.alternatives],
    }
    if view.phase3:
        evidence["uncertainty"] = {
            "quote": f"modeled P{view.priced_percentile}",
            "calibration": "not_validated",
            "measured_coverage": "not_assessed",
        }
    if view.uses_premium:
        evidence["specialized_items_rate_per_hour"] = money(row["premium_unit"])
    if view.target_date:
        evidence["target_date"] = view.target_date
        evidence["target_date_met"] = bool(row.get("meets_target"))
        if view.target:
            evidence["target_verdict"] = view.target["verdict"]
            evidence["dependency_chain_ends"] = view.target["chain_end"]
        if row.get("done_by_target_pct") is not None:
            evidence["done_by_target_percent"] = row["done_by_target_pct"]
    return evidence


def _milestone_evidence(m: dict, row: dict) -> dict:
    from app.services.engine_pricing_render import hours, money

    entry = {"milestone": m["id"], "titles": list(m["titles"]), "hours": hours(m["hours"]),
             "amount": money(row["milestone_amounts"][m["id"]])}
    for key in ("label", "note"):
        if m.get(key):
            entry[key] = m[key]
    if m.get("parts"):
        entry["parts"] = [{"activities": part["activities"], "requirements": list(part["r_ids"])} for part in m["parts"]]
    return entry


def build_packet(session: Session, proposal: Proposal, raw: dict, revision_id: str):
    """The review packet, rendered under the proposal's identity: the reviewers read (and the packet hashes) what the
    export prints."""
    from app.services.identity import identity_for, identity_scope

    with identity_scope(identity_for(session, proposal=proposal)):
        return _build_packet(session, proposal, raw, revision_id)


def _build_packet(session: Session, proposal: Proposal, raw: dict, revision_id: str):
    from app.services import document_service as docs
    from app.services.gov_document_service import markdown as gov_markdown

    from app.services.proposal_definition import writer_qa_records

    client = session.get(Client, proposal.client_id)
    # The reviewed run's discovery: a source-backed run's definition snapshot in place of meeting_notes.
    run = _revision_run(session, revision_id)
    qa = writer_qa_records(session, proposal.id, run if run is not None and run.proposal_id == proposal.id else None)
    # Check sizes before loading the text. Never send a partial transcript history to reviewers.
    sizes = session.exec(
        select(Transcript.id, func.length(Transcript.content)).where(Transcript.proposal_id == proposal.id)
        .order_by(Transcript.id).limit(101)
    ).all()
    if len(sizes) > 100 or sum(length for _, length in sizes) > 2_000_000:
        raise ValueError("This proposal has too much transcript material for one review.")
    transcripts = list(session.exec(
        select(Transcript).where(Transcript.proposal_id == proposal.id,
                                 Transcript.id.in_([key for key, _ in sizes])).order_by(Transcript.id)
    ).all()) if sizes else []
    prices = list(
        session.exec(
            only_prices(select(PricingModel).where(PricingModel.proposal_id == proposal.id))
            .order_by(PricingModel.created_at)
        ).all()
    )
    from app.services.engine_pricing import bind_gov, bind_standard, engine_offer_view, offer_applies

    # Reviewers read what ships: the engine offer's pricing is bound at render time (WS3c). The packet's
    # proposal version stays the digest of the stored raw draft.
    draft = parse_draft(raw)
    view = engine_offer_view(session, proposal) if offer_applies(session, proposal, draft) else None
    # An adopted engine offer keeps its price, whatever the stored draft says.
    hidden = view is None and draft_hides_prices(draft)
    if hidden:
        prices = []  # saved estimates still hold the prices the owner chose not to show
    if raw.get("template_key") == "gov":
        draft = bind_gov(session, proposal, draft)
    else:
        from app.services import engagement_binding

        draft = engagement_binding.bind(session, proposal, bind_standard(session, proposal, draft), charts=False)
    if raw.get("template_key") == "gov":
        rendered = gov_markdown(draft, proposal, client)
    else:
        rendered = docs._render_markdown(
            proposal,
            client,
            qa,
            prices[0] if prices else None,
            draft,
            Path("/tmp"),
            prepared_at=_draft_date(session, proposal, revision_id),
            glance_always=True,  # reviewers always see the glance page; include_glance only governs exports
        )
    documents = [document("proposal", "proposal", rendered, digest(raw))]
    for q in qa:
        documents.append(
            document(f"qa-{q.id}", "discovery", q.question + "\n" + q.answer)
        )
    for t in transcripts:
        documents.append(document(f"transcript-{t.id}", "transcript", t.content))
    documents.append(
        document("bid-context", "requirements", canonical(proposal.bid_context))
    )
    if proposal.notes:
        documents.append(document("proposal-notes", "discovery", proposal.notes))
    # When the engine offer applies it is the only calculator: stored pricing rows and snapshots are stale beside it.
    for p in ([] if view is not None else prices):
        documents.append(
            document(
                f"pricing-{p.id}", "calculator", canonical(p.model_dump(mode="json"))
            )
        )
    for key in (
        "pricing_model",
        "pricing_snapshot",
        "planning_table",
        "planning_scope",
        "subscription_pricing",
    ):
        if hidden and key in ("pricing_snapshot", "subscription_pricing"):
            continue
        if raw.get(key) and not (view is not None and key in ("pricing_model", "pricing_snapshot")):
            value = with_stated_pace(raw[key]) if key == "pricing_model" else raw[key]
            value = hours_only(value) if hidden and key == "pricing_model" else value
            documents.append(
                document(key.replace("_", "-"), "calculator", canonical(value))
            )
    if raw.get("template_key") != "gov":
        from app.services import quote
        from app.services.quote_view import review_document

        if quote.has_client_quote(proposal):
            documents.append(document("quote-lines", "calculator", canonical(review_document(proposal, draft))))
    if view is not None:
        # The adopted engine offer is the authoritative price for an engine-priced draft (WS3c); the writer
        # stores no pricing_model on that path. Client-safe figures only.
        documents.append(document("engine-offer", "calculator", canonical(engine_offer_evidence(view))))
    campaign_ids = json.loads(proposal.campaign_ids_json or "[]")
    for cid in sorted(campaign_ids):
        c = session.get(Campaign, UUID(cid))
        if c and c.is_active and c.organization_id == proposal.organization_id:
            documents.append(
                document(
                    f"campaign-{c.id}", "campaign",
                    canonical(campaign_without_prices(c) if hidden else c.model_dump(mode="json")),
                )
            )
    if client:
        internal = CLIENT_INTERNAL_FIELDS | {"billing_rate"} if hidden else CLIENT_INTERNAL_FIELDS
        documents.append(
            document("client", "buyer", canonical(client.model_dump(mode="json", exclude=internal)))
        )
    # Changes to rendering settings and evidence invalidate approval even if prose stays identical.
    binding = proposal_binding(proposal)
    missing = []
    if not (
        qa
        or transcripts
        or proposal.notes
        or proposal.bid_context.get("instructions")
        or proposal.bid_context.get("requirements")
    ):
        missing.append("Original discovery, requirements or RFP evidence is missing.")
    if not any(d["kind"] == "calculator" for d in documents):
        missing.append("An authoritative pricing/calculator snapshot is missing.")
    if proposal.bid_context.get("attachments"):
        missing.append(
            "Referenced bid attachments require their original extracted content and attribution in discovery before verification."
        )
    if "MSA template not found" in rendered or (
        raw.get("attach_msa") and not raw.get("msa_text", "").strip() and not raw.get("contract_attachments")
    ):
        missing.append("The selected contract attachment is unavailable.")
    issues = deterministic_checks(raw, get_org_settings(session, proposal).commercial)
    content_hash = digest(
        {
            "documents": documents,
            "draft": raw,
            "settings": binding,
            "missing": missing,
            "checks": issues,
        }
    )
    packet = {
        "schema_version": "1.0",
        "proposal_id": str(proposal.id),
        "proposal_revision_id": revision_id,
        "documents": documents,
        "claim_source_map": [],
        "content_sha256": content_hash,
        "source_policy": {
            "authoritative_document_ids": [
                d["document_id"]
                for d in documents
                if d["kind"]
                in {"discovery", "transcript", "requirements", "calculator"}
            ],
            "unresolved_conflicts": [],
            "missing_evidence": missing,
        },
        "deterministic_issues": issues,
    }
    if hidden:
        packet["source_policy"]["owner_decisions"] = [PRICES_TYPED_NOTE if draft_types_prices(draft) else PRICES_HIDDEN_NOTE]
    packet["packet_sha256"] = digest(packet)
    return packet


def deterministic_checks(raw, commercial=None):
    """`commercial`: the organization's group, for the planning guard's deposit split (None: DEFAULT_SETTINGS)."""
    issues = []
    cost = raw.get("pricing_model") or raw.get("pricing_snapshot", {}).get("cost_model")
    # Gov explicit fixed-price amounts: hours are informational hour-equivalents, never amount / rate.
    explicit = not raw.get("pricing_model") and (raw.get("pricing_snapshot") or {}).get("pricing_basis") == "explicit_amounts"
    if cost:
        milestones = cost.get("milestones", [])
        rate = cost.get("billing_rate", 0)
        own_rates = any(m.get("rate") is not None for m in milestones)  # then the lines multiply, and the total is their sum
        for i, m in enumerate(milestones):
            at = m["rate"] if m.get("rate") is not None else rate
            if not explicit and abs(m.get("hours", 0) * at - m.get("estimate", 0)) > 0.011:
                issues.append(
                    f"Milestone {i + 1}: hours × billing rate differs from amount."
                )
            if (
                m.get("tasks")
                and abs(sum(t.get("hours", 0) for t in m["tasks"]) - m.get("hours", 0))
                > 0.011
            ):
                issues.append(
                    f"Milestone {i + 1}: task hours differ from milestone hours."
                )
        if (
            milestones
            and abs(
                sum(m.get("estimate", 0) for m in milestones)
                - cost.get("total_budget", 0)
            )
            > 0.011
        ):
            issues.append("Milestone amounts do not sum to the quoted total.")
        if not explicit and not own_rates and abs(cost.get("total_hours", 0) * rate - cost.get("total_budget", 0)) > 0.011:
            issues.append("Total hours × billing rate differs from total budget.")
    if raw.get("planning_table"):
        from app.schemas.proposal_writer import ProposalDraft
        from app.services.proposal_writer_service import _planning_review

        status, error, _ = _planning_review(ProposalDraft.model_validate(raw), raw, commercial)
        if status == "needs_review":
            issues.append(error or "Planning delivery guard requires review.")
    if raw.get("template_key") == "gov":
        for item in raw.get("review_items", []):
            if not item.get("resolved"):
                issues.append("Gov review item: " + item["explanation"])
    return issues


def numbered_packet(packet):
    copy = json.loads(canonical(packet))
    for doc in copy["documents"]:
        doc["text"] = "\n".join(
            f"{i}: {line}" for i, line in enumerate(doc["text"].splitlines(), 1)
        )
    return copy


# Reviewer citations are verified one finding at a time (controller ruling C1, live Acme run of
# 2026-10-12). One imperfect citation used to reject the whole review: 30 of 31 attempts on a real
# 76 KB packet were discarded for quotes cited with the proposal as their own source, markdown or
# whitespace differences, "proposal:3 and proposal:78" locations or "..." excerpts. A reviewer
# PASS gates nothing under one-pass review, so a schema-valid review is always kept; only the
# findings whose proposal quote cannot be found are dropped, and every drop is counted.

# document-id:N, document-id:N-M, document-id:line N, document-id:lines N-M. Text around the
# token (" and ...", " (see also ...)", ", ...") is ignored: the first token naming a packet
# document is the location.
LOCATION = re.compile(
    r"([\w-]+):\s*(?:lines?\s*)?(\d+)(?:\s*[-\u2010-\u2015\u2212]\s*(\d+))?"
)
NOT_A_LOCATION = "location is not document-id:line N[-M]"
NOT_IN_PACKET = "location cites a document that is not in the evidence packet"
PROPOSAL_NOT_FOUND = "proposal quote not found in the proposal"
SOURCE_NOT_FOUND = (
    "source quote not found in the cited document or elsewhere in the evidence packet"
)
SOURCE_WITHOUT_QUOTE = "source location given without a source quote"
# Round 7 (C3): a proposal quote that is only a copied line-number prefix ("113:").
EMPTY_QUOTE = "empty quote"
# Markdown emphasis, code, heading and block-quote marks, plus backslash escapes (markdown "\*",
# and the escaped JSON nested in calculator snapshots), are dropped before a normalised match.
# An underscore between two letters or digits (snake_case, ids) is kept (round 6, C3).
_DROPPED = frozenset("*_`#>\\\u200b\u200c\u200d\ufeff")
_FOLDED = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201a\u201b\u2032", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f\u2033\u00ab\u00bb", '"'),
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    }
)
# Round 6 (C3): only real HTML tags (and comments) are hidden, never a "<...>" comparison.
_HTML_TAGS = (
    "a abbr b blockquote br caption center code col colgroup dd del div dl dt em figcaption"
    " figure font h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p picture pre q s small source"
    " span strike strong sub sup table tbody td tfoot th thead tr u ul"
).split()
_TAG = re.compile(
    r"<!--[^\n]{0,200}?-->|</?(?:" + "|".join(_HTML_TAGS) + r")(?:\s[^<>\n]{0,200})?\s*/?>",
    re.IGNORECASE,
)
_ELLIPSIS = re.compile(r"\.\.\.+|\u2026")
# Round 6 (C2): an elided quote needs at least two pieces; a piece with no letter or digit is
# ignored and every other piece needs this many letters and digits; the matched span may be at
# most 3x the quote's length or 12 lines.
_ELIDED_PIECE = 12
_ELIDED_SPAN_FACTOR = 3
_ELIDED_SPAN_LINES = 12
# Round 6 (C3): a quote found outside its cited lines needs this many letters and digits.
_RELOCATED_QUOTE = 20
# Round 7 (C3): a shorter quote verifies only when its cited span is at most this many lines.
_SHORT_QUOTE_SPAN_LINES = 12
# Reviewers see numbered lines ("12: text"); a quote that copies the number is read without it.
_LINE_PREFIX = re.compile(r"(?m)^[ \t]*\d+:[ \t]?")
_MAX_STARTS = 500


def normalise(text):
    """(folded text, original index of each folded character) for a lenient quote match.

    Drops markdown marks, backslash escapes and HTML tags, folds curly quotes and dashes,
    collapses whitespace to single spaces and lower-cases letters."""
    hidden = bytearray(len(text))
    for tag in _TAG.finditer(text):
        hidden[tag.start() : tag.end()] = b"\x01" * (tag.end() - tag.start())
    chars, index = [], []
    space = True  # No leading space.
    for i, ch in enumerate(text):
        if hidden[i]:
            continue
        if ch in _DROPPED and not (
            ch == "_" and 0 < i < len(text) - 1 and text[i - 1].isalnum() and text[i + 1].isalnum()
        ):
            continue
        ch = ch.translate(_FOLDED)
        if ch.isspace():
            if not space:
                chars.append(" ")
                index.append(i)
            space = True
            continue
        space = False
        for low in ch.lower():
            chars.append(low)
            index.append(i)
    if chars and chars[-1] == " ":
        chars.pop()
        index.pop()
    return "".join(chars), index


class _Document:
    """One packet document: its lines as numbered for reviewers, and a lazy folded copy."""

    def __init__(self, text):
        self.text = text
        self.lines = text.splitlines()
        self.starts = []
        offset = 0
        for line in text.splitlines(keepends=True):
            self.starts.append(offset)
            offset += len(line)
        self._folded = None

    @property
    def folded(self):
        if self._folded is None:
            self._folded = normalise(self.text)
        return self._folded

    def line(self, offset):
        """1-based number of the line holding the character at offset."""
        return max(1, bisect.bisect_right(self.starts, offset))

    def valid(self, lines):
        return bool(lines) and 1 <= lines[0] <= lines[1] <= len(self.lines)

    def folded_window(self, lines):
        """[lo, hi) of the folded text that comes from the given lines."""
        first, last = lines
        start = self.starts[first - 1]
        end = self.starts[last - 1] + len(self.lines[last - 1])
        index = self.folded[1]
        return bisect.bisect_left(index, start), bisect.bisect_left(index, end)

    def lines_of(self, start, end):
        return self.line(start), self.line(end)


def _nearest(spans, hint):
    """The (start line, end line) closest to the hinted start line; the first on a tie."""
    target = hint[0] if hint else 1
    return min(spans, key=lambda lines: abs(lines[0] - target))


def _occurrences(haystack, needle, limit=_MAX_STARTS):
    found, at = [], haystack.find(needle)
    while at >= 0 and len(found) < limit:
        found.append(at)
        at = haystack.find(needle, at + 1)
    return found


def _in_order(haystack, pieces, lo=0, hi=None):
    """(start, end) of the tightest match of pieces, in order, within haystack[lo:hi]."""
    hi = len(haystack) if hi is None else hi
    best = None
    start = haystack.find(pieces[0], lo, hi)
    for _ in range(_MAX_STARTS):
        if start < 0:
            break
        end = start + len(pieces[0])
        for piece in pieces[1:]:
            at = haystack.find(piece, end, hi)
            if at < 0:
                return best  # A later start cannot place the remaining pieces either.
            end = at + len(piece)
        if best is None or end - start < best[1] - best[0]:
            best = (start, end)
        start = haystack.find(pieces[0], start + 1, hi)
    return best


def _alnum(text):
    return sum(ch.isalnum() for ch in text)


def _elided_span_ok(document, match, needle_length):
    first, last = document.lines_of(document.folded[1][match[0]], document.folded[1][match[1] - 1])
    return (
        match[1] - match[0] <= _ELIDED_SPAN_FACTOR * needle_length
        or last - first + 1 <= _ELIDED_SPAN_LINES
    )


def _resolve_in(document, quote, hint):
    """The (start line, end line) where quote resolves in document, or None.

    In order: exact within the hinted lines; exact anywhere (nearest the hint); normalised within
    the hinted lines or anywhere; the elided form ("..." or "\u2026"): two or more pieces, each
    with at least 12 letters and digits (pieces with none are ignored), in order in the normalised
    document, within 3x the quote's length or 12 lines (tightest span). A match outside the hinted
    lines needs at least 20 letters and digits in the quote (round 6, C2 and C3); a shorter quote
    verifies only inside a cited span of at most 12 lines (round 7, C3)."""
    hinted = document.valid(hint)
    needle = normalise(quote)[0]
    relocatable = _alnum(needle) >= _RELOCATED_QUOTE
    if not relocatable and not (hinted and hint[1] - hint[0] + 1 <= _SHORT_QUOTE_SPAN_LINES):
        return None  # A short quote proves nothing across a wide span or elsewhere.
    if hinted and quote in "\n".join(document.lines[hint[0] - 1 : hint[1]]):
        return hint
    folded, index = document.folded
    window = document.folded_window(hint) if hinted else None
    if needle and window and folded.find(needle, *window) >= 0:
        return hint
    parts = _ELLIPSIS.split(quote)
    pieces = [normalise(part)[0] for part in parts]
    pieces = [p for p in pieces if _alnum(p) > 0]
    elided = len(parts) > 1 and len(pieces) >= 2 and all(_alnum(p) >= _ELIDED_PIECE for p in pieces)
    length = sum(len(p) for p in pieces) + max(0, len(pieces) - 1)
    if elided and window:
        match = _in_order(folded, pieces, *window)
        if match and _elided_span_ok(document, match, length):
            return hint
    if not relocatable:
        return None  # Short quotes verify only inside their cited lines.
    spans = [
        document.lines_of(at, at + len(quote) - 1)
        for at in _occurrences(document.text, quote)
    ]
    if spans:
        return _nearest(spans, hint)
    if needle:
        spans = [
            document.lines_of(index[at], index[at + len(needle) - 1])
            for at in _occurrences(folded, needle)
        ]
        if spans:
            return _nearest(spans, hint)
    if elided:
        match = _in_order(folded, pieces)
        if match and _elided_span_ok(document, match, length):
            return document.lines_of(index[match[0]], index[match[1] - 1])
    return None


def _parse_location(location, documents):
    """(document id, first line, last line) of the first token naming a packet document, or the
    reason it cannot be used."""
    tokens = list(LOCATION.finditer(location or ""))
    for token in tokens:
        if token.group(1) in documents:
            first = int(token.group(2))
            return token.group(1), first, int(token.group(3) or first)
    return NOT_IN_PACKET if tokens else NOT_A_LOCATION


def _canonical(document_id, first, last):
    if first == last:
        return f"{document_id}:line {first}"
    return f"{document_id}:lines {first}-{last}"


def _citation(documents, location, quote, side):
    """(canonical location, corrected, None) when the citation resolves, else (None, False,
    reason). A proposal quote must resolve in the proposal, wherever it was cited. A source
    quote may resolve in any packet document (the proposal too: internal inconsistencies are
    legitimate findings), the cited document first."""
    parsed = _parse_location(location, documents)
    if isinstance(parsed, str):
        return None, False, f"{side} {parsed}"
    cited, first, last = parsed
    stripped = _LINE_PREFIX.sub("", quote or "") if quote else quote
    if quote and side == "proposal" and not stripped.strip():
        return None, False, EMPTY_QUOTE  # Only a copied line-number prefix.
    quote = stripped
    if not quote:
        return None, False, SOURCE_WITHOUT_QUOTE
    if not any(ch.isalnum() for ch in quote):  # "**" or "|---|" cannot evidence a claim.
        return None, False, PROPOSAL_NOT_FOUND if side == "proposal" else SOURCE_NOT_FOUND
    if side == "proposal":
        targets = [("proposal", (first, last) if cited == "proposal" else None)]
        targets = [t for t in targets if t[0] in documents]
    else:
        targets = [(cited, (first, last))] + [
            (other, None) for other in documents if other != cited
        ]
    for document_id, hint in targets:
        found = _resolve_in(documents[document_id], quote, hint)
        if found:
            corrected = (document_id, *found) != (cited, first, last)
            return _canonical(document_id, *found), corrected, None
    return None, False, PROPOSAL_NOT_FOUND if side == "proposal" else SOURCE_NOT_FOUND


def verify_citations(result, packet):
    """Verify each finding's citations on its own. Returns (VerifiedReviewResult, check).

    A finding whose proposal quote does not resolve in the proposal is dropped as unverified. A
    finding whose proposal quote resolves but whose source does not is kept with its source
    fields cleared and source_unverified=True. Locations become document-id:line N or
    document-id:lines N-M, pointing at where the quote was found. The review itself stays valid:
    drops never fail or retry it. check records what happened for the attempt metadata and the
    report: dropped_findings (count and reasons), corrected_locations (citations that pointed
    elsewhere) and source_unverified."""
    from app.schemas.adversarial import VerifiedReviewResult

    documents = {d["document_id"]: _Document(d["text"]) for d in packet["documents"]}
    kept, dropped, unverified, corrected = [], [], [], 0
    for index, finding in enumerate(result.findings):
        data = finding.model_dump()
        location, moved, reason = _citation(
            documents, finding.proposal_location, finding.proposal_quote, "proposal"
        )
        if location is None:
            dropped.append(
                dict(
                    index=index,
                    severity=finding.severity,
                    category=finding.category,
                    proposal_location=finding.proposal_location,
                    reason=reason,
                )
            )
            continue
        data["proposal_location"] = location
        corrected += moved
        if finding.source_quote is not None or finding.source_location is not None:
            source, moved, reason = _citation(
                documents, finding.source_location, finding.source_quote, "source"
            )
            if source is None:
                unverified.append(
                    dict(index=index, source_location=finding.source_location, reason=reason)
                )
                data.update(source_quote=None, source_location=None, source_unverified=True)
            else:
                data["source_location"] = source
                corrected += moved
        kept.append(data)
    verified = VerifiedReviewResult.model_validate(
        dict(result.model_dump(), findings=kept)
    )
    return verified, dict(
        findings=len(result.findings),
        kept=len(kept),
        dropped_findings=len(dropped),
        dropped=dropped,
        corrected_locations=corrected,
        source_unverified=len(unverified),
        unverified_sources=unverified,
    )


def attempt_citations(attempt):
    """The citation check recorded in an attempt's metadata (None for attempts that failed
    before it or were recorded before per-finding verification)."""
    try:
        check = json.loads(attempt.metadata_json or "{}").get("citations")
    except (ValueError, AttributeError):
        return None
    return check if isinstance(check, dict) else None
