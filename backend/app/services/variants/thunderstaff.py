"""The Thunderstaff subscription variant.

Two-stage generation: the model selects connectors and writes narrative, then
Python computes every figure and renders the pricing section. The model never
writes a dollar amount.

The connector taxonomy below is ported from quote-core.ts ``categories`` as
pure data. That file's header forbids the current pricing flow from importing
PRICE_PER_SLOT, MGMT_RATE, the term build multipliers, or computeQuote -- none
are touched here. In particular the per-item ``slots`` weight is deliberately
dropped: it is a legacy build-pricing input with no meaning under
recurring-pricing, where every connector counts as one.
"""

from app.schemas.thunderstaff import ThunderstaffDraft, ThunderstaffPricingModel, ThunderstaffRoi
from app.services.pricing.thunderstaff import TIER_PRICE
from app.services.variants.base import ProposalVariant

KEY = "thunderstaff_subscription"
AGENT_KEY = "thunderstaff_writer"

CONNECTOR_TAXONOMY: list[dict] = [
    {
        "category": "Email & Messaging",
        "items": [
            {"id": "email_inbox", "label": "Email inbox", "tip": "Read, triage, and send from your inbox."},
            {"id": "sms", "label": "SMS / text", "tip": "Two-way SMS / text messaging."},
            {"id": "team_chat", "label": "Team chat — Slack / Teams", "tip": "Slack or Microsoft Teams messages and alerts."},
            {"id": "voice_phone", "label": "Voice / phone — RingCentral / Twilio", "tip": "Phone via RingCentral or Twilio."},
            {"id": "whatsapp", "label": "WhatsApp / messaging app", "tip": "WhatsApp and other messaging apps."},
        ],
    },
    {
        "category": "Documents & Files",
        "items": [
            {"id": "pdf_ocr", "label": "PDF parsing & OCR", "tip": "Parse and OCR PDFs and scanned documents."},
            {"id": "spreadsheet", "label": "Spreadsheet read / write — Excel / Sheets", "tip": "Read and write Excel or Google Sheets."},
            {"id": "doc_storage", "label": "Document storage — Drive / SharePoint / Dropbox", "tip": "Drive, SharePoint, Dropbox, OneDrive, or Box."},
            {"id": "doc_gen", "label": "Document generation — contracts, reports", "tip": "Generate contracts and reports from templates."},
            {"id": "esign", "label": "E-signature — DocuSign", "tip": "E-signature via DocuSign."},
        ],
    },
    {
        "category": "Business Apps",
        "items": [
            {"id": "crm", "label": "CRM — Salesforce / HubSpot / Twenty", "tip": "Salesforce, HubSpot, or Twenty CRM."},
            {"id": "erp", "label": "ERP / Accounting — NetSuite / QuickBooks / Sage", "tip": "NetSuite, QuickBooks, or Sage accounting."},
            {"id": "proj_mgmt", "label": "Project / task management", "tip": "Project and task management tools."},
            {"id": "helpdesk", "label": "Helpdesk / ticketing", "tip": "Helpdesk and ticketing systems."},
            {"id": "calendar", "label": "Calendar / scheduling", "tip": "Calendar and scheduling."},
            {"id": "hr_payroll", "label": "HR / payroll", "tip": "HR and payroll platforms."},
            {"id": "marketing", "label": "Marketing / email platform", "tip": "Marketing and email platforms."},
        ],
    },
    {
        "category": "Web & Portals",
        "items": [
            {"id": "vendor_portal", "label": "Vendor / supplier portal", "tip": "Browser automation for portals with no API."},
            {"id": "web_scraping", "label": "Website monitoring / scraping", "tip": "Website monitoring and scraping."},
            {"id": "web_form", "label": "Web form fill / submission", "tip": "Automated web form fill and submission."},
            {"id": "gov_portal", "label": "Customer / government portal — permits, claims", "tip": "Customer or government portals — permits, claims."},
        ],
    },
    {
        "category": "Databases & Custom Systems",
        "items": [
            {"id": "sql_db", "label": "SQL / database read-write", "tip": "Read and write SQL databases."},
            {"id": "rest_api", "label": "Internal REST API", "tip": "Internal REST API endpoints."},
            {"id": "webhook", "label": "Webhook in / out", "tip": "Inbound and outbound webhooks."},
            {"id": "data_warehouse", "label": "Data warehouse", "tip": "Data warehouse connections."},
        ],
    },
    {
        "category": "Desktop & Legacy",
        "items": [
            {"id": "fat_client", "label": "Desktop / fat-client app — e.g. Sage 100", "tip": "Desktop / fat-client apps like Sage 100."},
            {"id": "thin_client", "label": "Virtual desktop / thin-client — Citrix", "tip": "Virtual desktop / thin-client via Citrix."},
            {"id": "legacy_terminal", "label": "Legacy / terminal system", "tip": "Legacy or terminal systems."},
        ],
    },
    {
        "category": "Commerce & Payments",
        "items": [
            {"id": "stripe", "label": "Payment processor — Stripe", "tip": "Payment processing via Stripe."},
            {"id": "ecommerce", "label": "E-commerce — Shopify / Woo", "tip": "Shopify or WooCommerce storefronts."},
            {"id": "invoicing", "label": "Invoicing / billing", "tip": "Invoicing and billing systems."},
        ],
    },
    {
        "category": "Voice AI",
        "items": [
            {"id": "inbound_voice", "label": "Inbound voice agent", "tip": "Inbound voice agent (Iris-class)."},
            {"id": "outbound_voice", "label": "Outbound voice campaign", "tip": "Outbound voice campaigns."},
            {"id": "call_transcription", "label": "Call transcription / logging", "tip": "Call transcription and logging."},
        ],
    },
]


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def taxonomy_for_prompt() -> str:
    lines = []
    for category in CONNECTOR_TAXONOMY:
        lines.append(f"{category['category']}:")
        for item in category["items"]:
            lines.append(f"  - {item['id']}: {item['label']} — {item['tip']}")
    return "\n".join(lines)


def render_pricing_section(
    pricing: ThunderstaffPricingModel,
    roi: ThunderstaffRoi | None,
    payment_terms: str = "",
    commercial_terms: str = "",
    include_roi_note: bool = True,
    show_term_options: bool = True,
    first_month_due_at_signing: bool = False,
) -> str:
    """Render the client-facing pricing section entirely from computed values."""
    connectors_total = pricing.base_monthly - pricing.platform_fee
    discount_amount = pricing.base_monthly - pricing.recurring_monthly

    if pricing.line_items:
        connector_rows = [
            (
                item.label,
                f"{item.complexity} complexity" if item.complexity else "",
                _usd(item.amount),
            )
            for item in pricing.line_items
        ]
    elif pricing.complexity_mix and len(pricing.complexity_mix) > 1:
        # Show each tier on its own row so the client can see what drives cost.
        connector_rows = [
            (
                f"Connectors — {tier} complexity",
                f"{count} × {_usd(TIER_PRICE[tier])}",
                _usd(TIER_PRICE[tier] * count),
            )
            for tier, count in sorted(
                pricing.complexity_mix.items(),
                key=lambda item: -TIER_PRICE[item[0]],
            )
        ]
    else:
        connector_rows = [
            (
                "Connectors",
                f"{pricing.connector_count} × {_usd(pricing.tier_price)} ({pricing.complexity} complexity)",
                _usd(connectors_total),
            )
        ]

    if pricing.amortized_monthly > 0:
        intro = (
            "The engagement is priced as a managed subscription: a one-time setup fee to establish "
            f"the environment, then a flat monthly fee covering the platform and all "
            f"{pricing.connector_count} connectors. There is no separate build invoice — the build "
            "is amortized into the monthly fee across the commitment term."
        )
    else:
        covers = (
            f"all {pricing.connector_count} connectors"
            if pricing.platform_fee == 0
            else f"the platform and all {pricing.connector_count} connectors"
        )
        if pricing.build_list_cost == 0 and pricing.setup_fee == 0:
            intro = (
                "The engagement is priced as a pure monthly subscription with no build fee: a flat "
                f"monthly fee covering {covers} for the {pricing.term_months}-month term."
            )
        else:
            intro = (
                "The engagement is priced as a managed subscription: a one-time build investment due "
                f"at execution, then a flat monthly fee covering {covers} for the "
                f"{pricing.term_months}-month term."
            )
    parts = [
        "## Pricing Model",
        "",
        intro,
        "",
        "### How the Monthly Fee Is Computed",
        "",
        "| Component | Calculation | Monthly |",
        "|---|---|---|",
    ]
    if pricing.platform_fee > 0:
        parts.append(f"| Platform fee | flat | {_usd(pricing.platform_fee)} |")
    parts += [f"| {label} | {calc} | {amount} |" for label, calc, amount in connector_rows]
    # A subtotal row only earns its place when something is deducted below it.
    if pricing.base_monthly != pricing.monthly_shown:
        parts.append(f"| Base monthly | | {_usd(pricing.base_monthly)} |")
    if discount_amount > 0:
        parts.append(
            f"| {pricing.term_months}-month commitment | −{pricing.discount_rate:.0%} | "
            f"−{_usd(discount_amount)} |"
        )
    if pricing.amortized_monthly > 0:
        parts.append(
            f"| Amortized build | {_usd(pricing.build_cost)} ÷ {pricing.term_months} | "
            f"{_usd(pricing.amortized_monthly)} |"
        )
    if pricing.monthly_credit > 0:
        pre_credit = pricing.recurring_monthly + pricing.amortized_monthly
        pct = pricing.monthly_credit / pre_credit if pre_credit else 0
        parts.append(
            f"| Founding partner credit | −{pct:.0%} | −{_usd(pricing.monthly_credit)} |"
        )
    parts.append(f"| **Total monthly** | | **{_usd(pricing.monthly_shown)}** |")

    # A negotiated credit belongs to the term it was negotiated for. Applying it
    # across the comparison advertises terms that are not on offer, and because
    # longer terms carry a lower list price it makes the committed term look
    # like the worst option.
    if pricing.monthly_credit == 0 and show_term_options:
        parts += [
            "",
            "### Term Options",
            "",
            "| Term | Monthly | Setup (Day 1) | Contract Total |",
            "|---|---|---|---|",
        ]
        for row in pricing.term_comparison:
            star = " ⭐" if row.term_months == pricing.term_months else ""
            parts.append(
                f"| {row.term_months} months{star} | {_usd(row.monthly_shown)} | "
                f"{_usd(row.setup_fee)} | {_usd(row.contract_total)} |"
            )
    parts += [
        "",
    ]
    if pricing.build_list_cost > 0 or pricing.setup_fee > 0:
        parts += ["### Build Investment", "", "| Component | Amount |", "|---|---|"]
    if pricing.build_credit > 0:
        parts += [
            f"| Build (as specified) | {_usd(pricing.build_list_cost)} |",
            f"| Founding partner credit | −{_usd(pricing.build_credit)} |",
            f"| **Due at execution** | **{_usd(pricing.setup_fee)}** |",
        ]
    elif pricing.setup_fee > 0:
        parts.append(f"| **Due at execution** | **{_usd(pricing.setup_fee)}** |")
    parts += [
        "",
        "### Payment Schedule",
        "",
        "| Milestone | Amount | Timing |",
        "|---|---|---|",
    ]
    if first_month_due_at_signing:
        # No build fee: the first month is what is collected at signing, and the
        # term total already includes it.
        parts += [
            f"| Contract execution | {_usd(pricing.monthly_shown)} | First month, due at signing |",
            f"| Monthly subscription | {_usd(pricing.monthly_shown)}/mo | Months 2–{pricing.term_months} |",
        ]
    else:
        if pricing.setup_fee > 0:
            parts.append(f"| Contract execution | {_usd(pricing.setup_fee)} | Due at signing |")
        parts.append(
            f"| Monthly subscription | {_usd(pricing.monthly_shown)}/mo | "
            "Begins 30 days after contract execution |"
        )
    parts += [
        f"| **{pricing.term_months}-month contract total** | **{_usd(pricing.contract_total)}** | |",
        "",
        "There are no milestone invoices, no hourly billing, and no variable charges. "
        "Work outside the named connector scope requires a written Change Order.",
        "",
    ]
    if roi is None and not include_roi_note:
        # ROI lives in a separate report for some engagements; an omission note
        # would read as an apology for a gap that is not one.
        pass
    elif roi is None:
        parts += ["### Return on Investment", ""]
        parts.append(
            "A labor-savings analysis is not included in this proposal because discovery did "
            "not establish the three inputs it requires: headcount performing the work, their "
            "pay basis, and hours lost per day. Supply those and this section can be produced "
            "with the same rigor as the pricing above."
        )
    else:
        parts += [
            "### Return on Investment",
            "",
            "| Measure | Amount |",
            "|---|---|",
            f"| Burdened hourly cost | {_usd(roi.burdened_hourly)} |",
            f"| Hours recaptured per month | {roi.recaptured_hrs_month:,.0f} |",
            f"| Monthly labor savings | {_usd(roi.monthly_savings)} |",
            f"| Monthly subscription cost | {_usd(roi.monthly_cost)} |",
            f"| **Net monthly benefit** | **{_usd(roi.net_monthly)}** |",
            f"| Net annual benefit | {_usd(roi.annual_savings)} |",
        ]
        if roi.payback_months is not None:
            parts.append(f"| Payback period | {roi.payback_months:,.1f} months |")
        parts += [
            "",
            f"Figures assume {roi.employees} staff losing {roi.wasted_hrs_per_day:g} hours per day "
            f"across {20} working days per month, at a {1.3:g}× burden multiplier. Sales "
            "execution and adoption remain your downstream variables.",
        ]
    if payment_terms:
        parts += ["", payment_terms]
    if commercial_terms:
        # Operator-authored and appended verbatim. These clauses are legally
        # operative, so the writer never generates or paraphrases them.
        parts += ["", commercial_terms.strip()]
    return "\n".join(parts)


def render_writing_rules(payment_terms: str, signature_block: str, *, short: bool = False) -> str:
    # With no signature block (an organization with no signature) the letter is left unsigned.
    signature_rule = (f"  - End with this exact signature block:\n{signature_block}" if signature_block else
                      "  - Leave the executive summary unsigned.")
    return f"""Writing rules:
- Write for a ThunderStaff subscription engagement, not a consulting project. The client is buying an operated system, not a block of hours.
- Never write a dollar amount, a percentage, a monthly fee, a contract total, a term discount, or an hour estimate anywhere in any section. All pricing is computed separately and appended after you finish. Writing any figure yourself will contradict the computed pricing.
- Do not describe the work in hours, weeks of effort, milestones, sprints, or a delivery schedule tied to billing.
- Enumerate connectors as named delivery units, the way a scope-of-work table does: "CAD Ingestion Connector", "Amenity Sweep Connector", "Identity Resolution Engine". One connector is one buildable, separately maintainable unit.
- Count delivery units, not integration types. A single adapter serving eight county sources is ONE connector; a permit adapter serving seven municipal portals is ONE connector. But an ingestion adapter, an enrichment engine, a scoring engine, and an operator UI are FOUR connectors even if several speak HTTP.
- Do not collapse distinct delivery units because they share a transport. Anything that is separately built, separately monitored, and separately repairable is its own connector.
- The supplied taxonomy is a prompt for what kinds of integration exist. It is a checklist for coverage, not a menu to pick from, and its ids are not connector names.
- Give every connector a complexity of low, medium, or high. This directly sets the price, so judge it honestly: low is a scheduled poll or a flat export, medium is a bidirectional API integration, high is a multi-source adapter, a browser-automation portal connector, an enrichment or inference engine, or an operator-facing application surface.
- Base the connector list strictly on scope named or clearly implied in the discovery record. Do not pad the list, and do not omit a delivery unit the scope requires.
- Be honest when the discovery record does not establish something. Do not fill gaps with assumptions.
- Do not name the campaign, expose its raw assumptions, or mention "campaign" in client-facing sections. Treat campaign guidance as internal direction.
- Explicit In Scope, required, critical, must include, or most important items are protected scope. Do not move them into exclusions.
- Scope Limitations must state clearly what the subscription does not cover, including third-party subscription, API, usage, telephony, hosting, and data-license charges, and any portal that blocks automation.
- Client-facing sections must be clear, specific, defensible, and fit inside the MSA framework.
- Do not render internal notes, prompt instructions, or implementation detail into the client-facing proposal.
- Executive Summary requirements:
  - Start with a grateful thank-you to the client contact by name when known.
  - State plainly what the subscription operates on their behalf and why that is worth more than the manual process it replaces.
  - Describe the commitment in words only — the reader will see the computed figures in the pricing section.
  - End with a direct call to action, such as approving the proposal, confirming the kickoff session, or authorizing the environment setup.
{signature_rule}
- Pricing section requirements:
  - Leave the pricing field as an empty string. The pricing section is generated deterministically and will replace whatever you put there.
  - Payment terms are handled by the generated section: {payment_terms}

Page-fill targets for 12 point proposal formatting:
- Overview & Objectives should aim for 1,800-2,600 characters.
- Issues You Face should aim for 1,800-2,500 characters and must stay under 2,800 characters.
- Solutions That Define Success must fill one full page. Aim for 3,000-4,200 characters.
- Executive Summary should aim for 1,800-2,600 characters.
- If you cannot support a longer section from the provided facts, expand by explaining implications, tradeoffs, assumptions, and operating controls rather than inventing facts."""


THUNDERSTAFF = ProposalVariant(
    key=KEY,
    agent_key=AGENT_KEY,
    draft_model=ThunderstaffDraft,
    render_writing_rules=render_writing_rules,
)
