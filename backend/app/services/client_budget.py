"""What the client says they can spend is theirs. A person sees it where they decide (the card, the Price step, the
sentence the document prints beside the price). No step that sets hours or a price reads it: the price comes from the work,
worked backwards from the deliverables (owner's rule, 17-54). So two briefs that differ only in the budget they name give
the writer, the planner and the price suggestions the same instructions."""

import re

NAMED = "[a budget the client named]"
RULE = ("Client budget: kept from you on purpose. Work out the hours from the deliverables, backwards from what has to be "
        "delivered; the price is those hours at the rate. Never size the work, the hours or the price to a budget.")
NONE = "Target client budget: not provided"
MONTHLY_RULE = "Client monthly budget: kept from you on purpose. It sets no hours and no fee."
# An amount as people write one: $9,000 · 9000 · 9,000.00 · $9k · 9K · 9000 dollars.
_AMOUNT = re.compile(r"(?<![\w.,])(?P<sign>\$\s?)?(?P<digits>\d{1,3}(?:,\d{3})+|\d+)(?P<cents>\.\d+)?(?P<k>\s?[kK]\b)?"
                     r"(?P<word>\s?(?:dollars|usd|bucks)\b)?(?![\d,]*\d)", re.IGNORECASE)


def kept_out(text: str, *budgets: float | None) -> str:
    """`text` without the amounts the client named as their budget. An amount counts when it is that figure and is marked
    as money ("$", "k", "dollars") or is 1,000 or more; a bare small number can be anything (users, seats, days)."""
    wanted = {round(float(budget), 2) for budget in budgets if budget}
    if not text or not wanted:
        return text

    def swap(match: re.Match) -> str:
        value = float(match["digits"].replace(",", "") + (match["cents"] or "")) * (1000 if match["k"] else 1)
        marked = bool(match["sign"] or match["k"] or match["word"]) or value >= 1000
        if not match["sign"] and text[max(match.start() - 1, 0)] == "-":
            return match[0]  # the end of a phone number or of a reference, not an amount
        return NAMED if marked and round(value, 2) in wanted else match[0]

    return _AMOUNT.sub(swap, text)


def amounts_in(words: str | None) -> list[float]:
    """Every amount in the client's own words for their budget: "$9,000", "about 24k", "between $8,000 and $10,000"."""
    return [float(m["digits"].replace(",", "") + (m["cents"] or "")) * (1000 if m["k"] else 1) for m in _AMOUNT.finditer(words or "")]


def named_for(session, proposal) -> list[float]:
    """The amounts the client named as their budget in what was pasted for this proposal (the first reading keeps their
    words). Empty when they named none, or when the proposal was not made from pasted material."""
    from app.services import proposal_intake

    if session is None or proposal is None or proposal.id is None:
        return []
    run = proposal_intake._run(session, proposal.id)
    return amounts_in(proposal_intake._kept(run).budget) if run is not None else []
