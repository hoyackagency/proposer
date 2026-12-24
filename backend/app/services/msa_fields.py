"""Fill MSA-2026 placeholders and its Exhibit A Statement of Work from the proposal (spec 2026-10-12-msa-2026)."""

import re

from app.core.config import get_settings
from app.models import Client, Proposal
from app.schemas.defaults_snapshot import MsaFieldDefaults
from app.schemas.proposal_writer import EngagementTerm, Exhibit, ProposalDraft
from app.services.commercial import validity_sentence
from app.services.quote import quote_markdown

PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_\\]+)\s*\}\}")
BLANK = "\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_"
UPWORK_PAYMENT_CLAUSE = (
    "Because this engagement is contracted through Upwork, all fees under this Agreement and every Statement of Work, "
    "including milestone payments, are funded and paid through Upwork in accordance with the Upwork Terms of Service. "
    "Upwork's payment, escrow and dispute terms control over any conflicting invoicing, interest, collection or payment "
    "provision of this Agreement. Notices under Section 14 may also be given through Upwork messages, and each Party's "
    "address for notice is the address it has on file with Upwork."
)
COMMITMENT_OFF_CLAUSE = (
    "Sections 2.8(b), 3.2.1 and 3.6 (the commitment provisions) apply only when a Statement of Work states a Minimum "
    "Monthly Commitment. No Statement of Work under this Agreement states one, so no Minimum Monthly Commitment, Early "
    "Termination Fee or Transition Services Fee is payable."
)
COMMITMENT_ON_CLAUSE = "The commitment provisions in Sections 2.8(b), 3.2.1 and 3.6 apply to this Agreement."
# The placeholder values no setting owns (the nine that do come from the organization's contract settings).
DEFAULTS = {
    "effective_date": "the date of the last signature below",
    "sow_date": "the Effective Date",
    "early_termination_payment_days": "thirty (30)",
    "development_price_definition": "the total fees paid and payable under all Statements of Work issued under this Agreement",
    "hoyack_content_definition": (
        "the Development Tools and any other software, data, materials or content that Hoyack owns or licenses "
        "independently of this Agreement and provides in connection with the Services"
    ),
    "client_content_definition": "all data, content, materials, trademarks and information that Client or its agents provide to Hoyack in connection with this Agreement",
}
# Keep the historical placeholder keys so previously uploaded templates continue to work.
_PROVIDER_KEYS = ("hoyack_content_definition", "client_content_definition")


def provider_definitions(values: dict, provider: str) -> dict:
    """Reword only the built-in definitions. Preserve customer-authored text verbatim."""
    return {key: DEFAULTS[key].replace("Hoyack", provider) for key in _PROVIDER_KEYS
            if values.get(key) == DEFAULTS[key]}


def _proposal_provider(proposal: Proposal) -> str:
    from app.services.identity import current_identity, export_name

    identity = current_identity()
    if identity.organization_id == proposal.organization_id:
        return export_name(identity) or "the provider"
    if proposal.organization_id == get_settings().legacy_msa_organization_id:
        return "Hoyack"
    return "the provider"


_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
         "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_WORDED_KEYS = ("initial_term_months", "renewal_term_months", "strategic_extension_months", "termination_notice_days",
                "transition_assistance_days", "early_termination_payment_days")


def number_words(n: int) -> str:
    """A number from 0 to 999 as the MSA prints it: "twelve (12)", "forty-five (45)", "one hundred twenty (120)"."""
    if not 0 <= n <= 999:
        raise ValueError(f"number_words takes 0 to 999, not {n}")
    parts = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} hundred")
    if rest or not hundreds:
        if rest < 20:
            parts.append(_ONES[rest])
        else:
            tens, ones = divmod(rest, 10)
            parts.append(_TENS[tens] + (f"-{_ONES[ones]}" if ones else ""))
    return f"{' '.join(parts)} ({n})"


def msa_default_values(defaults: MsaFieldDefaults) -> dict[str, str]:
    """The placeholder strings of an MSA defaults record: the term and notice numbers in words, the transition percent
    as a bare number, every string as is. With the seed contract this is today's fifteen strings."""
    values = defaults.model_dump()
    return {key: number_words(value) if key in _WORDED_KEYS else str(value) for key, value in values.items()}


COMMITMENT_OFF_VALUES = {
    "minimum_monthly_commitment_words": "Zero",
    "minimum_monthly_commitment_amount": "0.00",
    "early_termination_fee_months": "zero (0)",
    "transition_fee_months": "zero (0)",
}
SOW_ORDER = ("scope", "schedule", "fees", "support", "additional")
SOW_KEYS = {
    "scope": "sow_scope_product_and_specifications",
    "schedule": "sow_schedule_milestones_and_responsibilities",
    "fees": "sow_fees_rates_and_payment_terms",
    "support": "sow_support_and_maintenance",
    "additional": "sow_additional_project_details",
}
CONTROL_KEYS = {"commitment_package", "sow_warranty_days"}


def used_keys(template_text: str) -> set[str]:
    """Placeholder keys the template text actually uses."""
    return {match.group(1).replace("\\", "") for match in PLACEHOLDER_RE.finditer(template_text)}


# Generic words for client details the owner has not supplied yet (spec 2026-10-18-ws17). Order is report order.
CLIENT_GENERICS: dict[str, str] = {
    "client_legal_name": "Private company",
    "client_entity_type": "company",
    "client_formation_jurisdiction": "privately held",
    "client_notice_address": "Unknown address",
    "client_signatory_name": "Authorized signatory",
    "client_signatory_title": "Authorized representative",
    "client_project_manager": "Client's designated project manager",
}


UNKNOWN_ADDRESS_CLAUSE_RE = re.compile(r"\s+with offices located at\s+\{\{\s*client\\?_notice\\?_address\s*\}\}")


def drop_unknown_address(text: str, gaps: list[str]) -> str:
    """Omit the office clause when its address is a gap; retain the gap report."""
    return UNKNOWN_ADDRESS_CLAUSE_RE.sub("", text) if "client_notice_address" in gaps else text


def _key(raw: str) -> str:
    return raw.replace("\\", "")


def _scalar(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def binds_schedules(template_text: str) -> bool:
    return any(_key(m.group(1)) == SOW_KEYS["schedule"] for m in PLACEHOLDER_RE.finditer(template_text))


def fill_msa(text: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """Replace every {{key}}; an unknown or empty value prints a blank line and is reported once in missing."""
    missing: list[str] = []

    def replace(match: re.Match) -> str:
        key = _key(match.group(1))
        value = values.get(key)
        if value is None or not str(value).strip():
            if key not in missing:
                missing.append(key)
            return BLANK
        return str(value)

    return PLACEHOLDER_RE.sub(replace, text), missing


def _section_of(item: Exhibit) -> str:
    if item.sow_section:
        return item.sow_section
    return "schedule" if item.source == "computed" else "additional"


def sow_schedules(items: list[Exhibit]) -> dict[str, list[tuple[str, Exhibit]]]:
    """Exhibit tables grouped by SOW section and numbered Schedule A-1, A-2... in SOW order."""
    grouped: dict[str, list[tuple[str, Exhibit]]] = {section: [] for section in SOW_ORDER}
    number = 0
    for section in SOW_ORDER:
        for item in items:
            if _section_of(item) == section:
                number += 1
                grouped[section].append((f"Schedule A-{number}", item))
    return grouped


def _schedule_markdown(label: str, item: Exhibit) -> str:
    from app.services.exhibits import exhibit_table_markdown

    parts = [f"### {label} — {item.title}"]
    if item.intro.strip():
        parts.append(item.intro.strip())
    parts.append(exhibit_table_markdown(item))
    return "\n\n".join(parts)


def _with_schedules(text: str, schedules: list[tuple[str, Exhibit]]) -> str:
    return "\n\n".join([text, *(_schedule_markdown(label, item) for label, item in schedules)]).strip()


def _support_text(proposal: Proposal, draft: ProposalDraft) -> str:
    from app.services.commercial import SUPPORT_PRICE_NOT_SHOWN, draft_hides_prices
    from app.services.support_pricing import sow_sentence, support_terms

    if proposal.support_annual_percent and draft_hides_prices(draft):
        return SUPPORT_PRICE_NOT_SHOWN
    terms = support_terms(proposal, draft)
    return sow_sentence(terms) if terms else "Support and maintenance are not included and are quoted on request under Section 2.3."


CHART_MARKER_LINE_RE = re.compile(r"^<!-- chart:[a-z_]+ -->\n*", re.M)


def _without_chart_markers(text: str) -> str:
    """Pricing without the render-time chart markers (WS12 puts them in the model path's Pricing): no chart in the SOW."""
    return CHART_MARKER_LINE_RE.sub("", text)


MONTH_WORDS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve")


def sow_term_sentence(term: EngagementTerm | None) -> str | None:
    if term is None or term.then != "month_to_month":
        return None
    duration = "month to month"
    if term.initial_months:
        months = term.initial_months
        words = MONTH_WORDS[months - 1] if 1 <= months <= 12 else str(months)
        duration = f"for an initial {words} months and then month to month"
    return (f"Term: notwithstanding Section 5.1.1, this Statement of Work runs {duration}; "
            "either Party may end it on thirty (30) days' notice.")


def _sow_values(proposal: Proposal, draft: ProposalDraft, overrides: dict) -> dict[str, str]:
    from app.services.commercial import draft_hides_prices, draft_types_prices
    from app.services.engagement import with_plan_pace

    schedules = sow_schedules(draft.exhibits)
    scope = (
        f'The Product and Services are described in {_proposal_provider(proposal)}\'s proposal "{_scalar(proposal.title)}" (sections Overview & '
        "Objectives and Solutions That Define Success), which is incorporated into this Statement of Work."
    )
    subject = "Milestones and their scope" if draft_hides_prices(draft) else "Milestones, their scope and their prices"
    schedule = (
        f"{subject} are set out in Fees and Payment below. Client responsibilities are set "
        "out in Section 2.4 and in the incorporated proposal."
    )
    if draft_types_prices(draft):  # no milestones: the items with their prices are in Fees and Payment
        schedule = ("The scope is set out in the incorporated proposal, and the priced items in Fees and Payment below. "
                    "Client responsibilities are set out in Section 2.4 and in the incorporated proposal.")
    contract = getattr(draft, "engine_contract", None) or {}
    fees = _without_chart_markers(contract.get("fees") or with_plan_pace(draft.pricing, getattr(draft, "pricing_model", None))).strip()
    if contract.get("schedule"):
        schedule = f"{schedule}\n\n{contract['schedule']}"
    block = quote_markdown(proposal, draft)
    if block:
        fees = f"{fees}\n\n{block}"
    if proposal.upwork_safe:
        fees = f"{fees}\n\n{UPWORK_PAYMENT_CLAUSE}"
    if sentence := validity_sentence(proposal):
        fees = f"{fees}\n\n{sentence}"
    additional = ""
    if draft.scope_limitations and not proposal.hide_scope_limitations:
        additional = "Exclusions and conditions:\n\n" + "\n".join(f"- {_scalar(item)}" for item in draft.scope_limitations)
    term = sow_term_sentence(getattr(draft.pricing_model, "engagement_term", None))
    additional = "\n\n".join(part for part in (term, additional) if part) or "None."
    texts = {"scope": scope, "schedule": schedule, "fees": fees, "support": _support_text(proposal, draft), "additional": additional}
    return {SOW_KEYS[section]: _with_schedules(texts[section], schedules[section]) for section in SOW_ORDER}


def msa_values_and_gaps(proposal: Proposal | None, client: Client | None, draft: ProposalDraft | None, *,
                        defaults: MsaFieldDefaults | None = None) -> tuple[dict[str, str], list[str]]:
    """Every placeholder value (later sources winning: the proposal's defaults snapshot, client, proposal, commitment,
    Upwork, SOW, overrides), plus the client keys that print a generic word because nothing supplied them."""
    from app.services import defaults_snapshot  # lazy: defaults_snapshot reads DEFAULTS from this module at import time

    overrides = proposal.msa_fields if proposal else {}
    values = msa_default_values(defaults or defaults_snapshot.snapshot_msa_defaults(proposal))
    if proposal is not None:
        values.update(provider_definitions(values, _proposal_provider(proposal)))
    if client:
        for key, value in (
            ("client_legal_name", (client.legal_name or "").strip() or client.company_name),
            ("client_entity_type", client.entity_type),
            ("client_formation_jurisdiction", client.formation_jurisdiction),
            ("client_notice_address", client.address),
            ("client_signatory_name", client.contact_name),
            ("client_project_manager", client.contact_name),
            ("client_signatory_title", client.contact_title),
        ):
            if value and str(value).strip():
                values[key] = _scalar(value)
    if proposal:
        values["project_name"] = _scalar(proposal.project_name or proposal.title)
    if overrides.get("commitment_package") is True:
        clause = COMMITMENT_ON_CLAUSE
    else:
        clause = COMMITMENT_OFF_CLAUSE
        values.update(COMMITMENT_OFF_VALUES)
    if proposal and proposal.upwork_safe:
        clause = f"{clause} {UPWORK_PAYMENT_CLAUSE}"
    values["commitment_package_applicability_clause"] = clause
    if proposal and draft:
        values.update(_sow_values(proposal, draft, overrides))
    for key, value in overrides.items():
        if key not in CONTROL_KEYS and value is not None:
            values[key] = _scalar(value)
    gaps = [key for key in CLIENT_GENERICS if not values.get(key, "").strip()]
    for key in gaps:
        values[key] = CLIENT_GENERICS[key]
    return values, gaps


def msa_field_values(proposal: Proposal | None, client: Client | None, draft: ProposalDraft | None) -> dict[str, str]:
    return msa_values_and_gaps(proposal, client, draft)[0]
