"""The Hoyack consultative variant -- the default, and today's behavior.

The writing-rules text below was moved verbatim out of
proposal_writer_service._proposal_context. tests/test_golden_hoyack.py pins the
rendered prompt; if it fails after an edit here, the text drifted. Restore it
rather than regenerating the snapshot.
"""

from app.schemas.proposal_writer import ProposalDraft
from app.services.commercial import HIDDEN_PRICES_WRITER_RULE
from app.services.identity import current_identity, vendor_text
from app.services.variants.base import ProposalVariant

KEY = "hoyack_consultative"
AGENT_KEY = "proposal_writer"
_SIGNATURE_SLOT = "\x00signature-rule\x00"
_TERMS_SLOT = "\x00payment-terms\x00"


# With hidden prices each rule that starts as the key does is replaced by the text, or left out when it is None. The keys
# name the template's own text, so a template edit that loses one fails in _with_rules instead of keeping a price rule.
_HIDDEN_PRICE_RULES: dict[str, str | None] = {
    "- If a campaign is selected, use its default pricing table": (
        "- If a campaign is selected, use its workflow hour assumptions as the starting point for the milestones, then adapt "
        "to the actual scope and constraints. Do not copy campaign rows that the scope does not support."),
    "- Be honest about budget/scope tension": f"- {HIDDEN_PRICES_WRITER_RULE}",
    "- When the client directly asks for an estimate": (
        "- When the client directly asks for hours, dates, a score, a recommendation, a choice or a split, answer it with a "
        "provisional figure or choice and the one-line assumption it rests on. Never defer a direct ask to a validation step; "
        "validation may refine the answer but never replaces it. When the client asks what Hoyack's own work costs, leave it "
        "to the Pricing section. Third-party costs the client asks for (hardware, subscriptions, licences, API or running "
        "costs) and the client's own staff time are given as provisional ranges, each with its assumption, and labelled as "
        "estimates outside Hoyack's price. Client facts (budgets, deadlines, names) are never invented."),
    "- The Pricing Model Expert may estimate": (
        "- The Pricing Model Expert may estimate delivery hours from the supported scope and must record constraint rationale."),
    "- If constraints include a lower hourly rate": (
        "- If constraints include an initial mapping phase, reflect that in phase design."),
    "- Use the client's blended billing rate": None,
    "- If a proposal-level billing_rate_override": None,
    "- If budget constraints are lower than": None,
    "- If the protected scope still cannot fit the budget": (
        "- Keep the protected items in scope whatever budget the client states, and do not compare the work with it."),
    "- If a constraint overrides a prior internal estimate": (
        "- If a constraint overrides a prior internal estimate or pricing object, do not tell the client about the override. "
        "The client's own dates are always named."),
    "  - Use a Markdown table with columns": "  - Use a Markdown table with columns: Milestone, Scope, Hours, Notes.",
    "  - After the table, include this exact payment-terms statement": "  - State no payment terms.",
}


# The template speaks of Hoyack's own automation work. In a client workspace each rule that starts as the key does is
# replaced by the text, or left out when it is None: such a firm may sell anything.
_CLIENT_WORKSPACE_RULES: dict[str, str | None] = {
    "- Hoyack can internally deliver in 100-hour/two-week sprint windows": None,
    "- If budget constraints are lower than": (
        "- If budget constraints are lower than the full estimated work, shrink optional work, depth or polish, or move it to "
        "a later stage rather than removing protected scope."),
    "- Do not imply full downstream systems": "- Do not imply that work outside the stated scope is included.",
    "  - Reassure the client, in the first person": (
        "  - Reassure the client, in the first person, that I am the right partner for this scope because the work is "
        "practical, controlled and based on what they told me."),
    "  - Hype the business upside": "  - Show the value of the approved scope, using only benefits the facts support.",
    "  - For AI Automation campaigns": None,
}


def _with_rules(rules: str, replacements: dict[str, str | None]) -> str:
    waiting = dict(replacements)
    lines = []
    for line in rules.split("\n"):
        start = next((key for key in waiting if line.startswith(key)), None)
        text = line if start is None else waiting.pop(start)
        if text is not None:
            lines.append(text)
    if waiting:
        raise RuntimeError(f"The writing rules no longer hold: {', '.join(waiting)}")
    return "\n".join(lines)


def render_writing_rules(payment_terms: str, signature_block: str, *, short: bool = False, hidden: bool = False,
                         internal: bool = True) -> str:
    """`hidden`: the owner does not show prices, so no rule asks for a price, a budget comparison or payment terms.
    `internal`: the internal workspace's own rules; a client workspace gets neutral ones."""
    # The signer is the bound identity's (the seed when unbound); with no signature block the writer writes for the
    # applicant and leaves the letter unsigned.
    signature = current_identity().settings.signature
    voice = f"as {signature.name}" if signature is not None else "for the applicant"
    signature_rule = (f"  - End with this exact signature block:\n{signature_block}" if signature_block else
                      "  - Leave the executive summary unsigned.")
    # The template names the vendor through vendor_text (11-03); the payment terms and the signature block are put in
    # afterwards, so they are never rewritten.
    rules = f"""Writing rules:
- Preserve Hoyack's founder-led, practical style.
- If a campaign is selected, follow its guidance: write in the campaign's voice & tone, lead with its win themes, frame the work for its target client profile, and default scope to its deliverables and exclusions unless the discovery record explicitly overrides them.
- If a campaign is selected, use its default pricing table and workflow hour assumptions as the starting point for the pricing model, then adapt to the actual scope, constraints, and budget. Do not copy campaign rows that the scope does not support.
- Do not name the campaign, expose its raw assumptions, or mention "campaign" in client-facing sections. Treat campaign guidance as internal direction.
- Be honest about budget/scope tension: name the client's stated budget, cap or monthly band, and when the priced scope exceeds it say so plainly with the reason.
- Do not invent budget constraints, meeting facts, commitments, or client objections that are not in the provided context.
- Do not invent client budgets, caps, rates, deadlines, or commitments.
- When the client directly asks for an estimate, a score, a recommendation, a choice or a split, answer it with a provisional figure or choice and the one-line assumption it rests on ('about $X, assuming Y'). Never defer a direct ask to a validation step; validation may refine the answer but never replaces it. Prices, hours and rates for Hoyack's own work come only from the pricing model. Third-party costs the client asks for (hardware, subscriptions, licences, API or running costs) and the client's own staff time are given as provisional ranges, each with its assumption, and labelled as estimates outside Hoyack's price. Client facts (budgets, deadlines, names) are never invented.
- The Pricing Model Expert may estimate delivery hours from the supported scope, but must use the client billing rate and record constraint rationale.
- Outside the structured pricing model, if process mapping is described qualitatively with no hours, do not assign it a casual hour range or dollar range in prose.
- If constraints include a lower hourly rate or initial mapping phase, reflect that in pricing and phase design.
- Use the client's blended billing rate for cost calculations unless constraints explicitly override it.
- If a proposal-level billing_rate_override is present, use it as the blended billing rate.
- Use the selected pricing method. If it is auto, choose the method that best fits the campaign, constraints, and scope.
- Open with the pace the app sets (15 hours per week by default). In prose, name only the weekly pace the pricing model holds. Never raise the pace to meet a date; the app adds a faster option to Pricing when the default misses the client's date, and the prose may mention it.
- Hoyack can internally deliver in 100-hour/two-week sprint windows; the client-facing opening pace is the default from context.
- Explicit In Scope, required, critical, must include, or most important items are protected scope.
- Do not move protected scope into exclusions, scope limitations, or deferred items unless the user explicitly removes it.
- If budget constraints are lower than the full estimated work, shrink optional/stretch work, integrations, implementation depth, polish, or post-MVP scope rather than removing protected scope.
- If the protected scope still cannot fit the budget, keep the protected items in scope, price them, and state plainly that the price exceeds the client's budget and why (Pricing prints the gap).
- Treat later constraints as controlling. Do not discuss older/default pricing that has been overridden.
- If a constraint overrides a prior internal estimate or pricing object, do not tell the client about the override. This covers Hoyack's internal estimates only: the client's own budget, cap and dates are always named.
- Write every client-facing section in the first person singular {voice} (I, me, my), never we, us, our or the team; say my team only where delivery by others matters. Say plainly that I can do this work; do not walk the client through every part of the task.
- Client-facing sections are the armor. They must be clear, specific, defensible, and fit inside the MSA framework.
- Do not render internal adversarial debate, superseded estimates, prompt instructions, or implementation notes into the client-facing proposal.
- Do not imply full downstream systems, reporting, claims, data migration, crawling, or third-party integration work is included unless the scope and budget explicitly support it.
- Research tasks are internal planning support unless explicitly requested for the client-facing proposal.
- Research mode off means research_plan must be an empty array.
- Research mode plan means research_plan lists concise internal validation tasks; validation refines an answer the client asked for and never replaces it.
- Research mode deep means research_plan should include deeper internal research tasks, source targets, and adversarial validation checks. Do not pretend live external research was completed; list the exact research work to perform unless the context already contains the facts.
- Executive Summary requirements:
  - Start with a grateful thank-you to the client contact by name when known.
  - Reassure the client, in the first person, that I am the right partner for this scope because the work is practical, controlled, and grounded in their real workflow.
  - Hype the business upside of the approved scope: speed, clarity, reduced manual effort, better structure, safer handoffs, and a foundation for future automation where supported by the facts.
  - Define the scope in plain business terms so the excitement does not blur boundaries.
  - End with a direct call to action, such as approving the proposal, confirming the first working session, sending the required source materials, or authorizing kickoff.
  - Do not end passively. The client should know the exact next step.
{_SIGNATURE_SLOT}
- Pricing section requirements:
  - Pricing is a scannable milestone page, not a persuasive essay.
  - Use a Markdown table with columns: Milestone, Scope, Hours, Estimate, Notes.
  - Base milestones on the project requirements, constraints, and determined scope of work.
  - Render client-facing milestone detail only. Do not include internal task-level estimates in the proposal.
  - For AI Automation campaigns, prefer separate milestone rows for base harness setup, system connections, workflow design, skill build, and iteration turns when those activities are in scope.
  - Keep the table to {'2-3' if short else '2-5'} rows and keep notes short.
  - After the table, include this exact payment-terms statement once: {_TERMS_SLOT}
  - Keep any other post-table text to at most one short sentence about approval, pacing, or change control.

Page-fill targets for 12 point proposal formatting:
- Assume one full page is roughly 3,000-3,600 characters of prose after headings, depending on bullets and whitespace.
- Overview & Objectives should aim for 1,800-2,600 characters.
- Issues You Face should aim for 1,800-2,500 characters and must stay under 2,800 characters so it does not spill onto a second printed page.
- Solutions That Define Success must fill one full page. Aim for 3,000-4,200 characters.
- Pricing should be one of the easiest pages to digest. Aim for a concise milestone table plus 0-2 short sentences, generally 900-1,700 characters.
- Executive Summary should be a light page. Aim for 1,800-2,600 characters, roughly 60%-80% of a page.
- If you cannot support a longer section from the provided facts, expand by explaining implications, tradeoffs, assumptions, and review controls rather than inventing facts."""
    if not internal:
        rules = _with_rules(rules, _CLIENT_WORKSPACE_RULES)
    if hidden:
        rules = _with_rules(rules, _HIDDEN_PRICE_RULES)
    rules = vendor_text(rules).replace(_SIGNATURE_SLOT, signature_rule).replace(_TERMS_SLOT, payment_terms)

    if short:
        executive_start = rules.index("- Executive Summary requirements:")
        pricing_start = rules.index("- Pricing section requirements:")
        rules = (
            rules[:executive_start]
            + "- Executive Summary requirements:\n  - Follow the short-bid executive_summary instruction supplied with the writer task; the normal gratitude, partner, approval and signature requirements do not apply.\n"
            + rules[pricing_start:]
        )
        rules = rules.split("Page-fill targets", 1)[0] + f"""Short-bid targets (the client asked for a short proposal):
- Overview & Objectives: at most 700 characters.
- Issues You Face: at most 700 characters.
- Solutions That Define Success: at most 1,200 characters.
- Executive Summary: at most 900 characters.
- Pricing: the table{'' if hidden else ' and the payment terms'} only."""
    return rules


HOYACK = ProposalVariant(
    key=KEY,
    agent_key=AGENT_KEY,
    draft_model=ProposalDraft,
    render_writing_rules=render_writing_rules,
)
