"""A value of a review in a few words of a person, for a button, a question or the chat. By code only.

`None` when there are no such words: then nobody can say yes or no to it, and it is no question."""
from app.services.planning_documents.templates import READY_MADE
from app.services.setup_fill import kinds

_WAYS = {"auto": "We choose for each proposal", "t_and_m": "By the hour", "fixed_price": "Fixed price",
         "value_pricing": "By what it is worth to the client", "subscription": "Subscription", "license": "License"}
_PLANS = {"sfp": "Simple function points", "story_points": "Story points", "bottom_up": "Bottom-up estimate", "mixed": "Mixed"}
_FORMAL = {"default": "Standard proposal", "gov": "Responding to a formal RFP/RFQ"}
_CHOICES = {"default_pricing_method": _WAYS, "pricing_method": _WAYS, "bidding_methodology": _PLANS, "proposal_template": _FORMAL,
            "renewal": {"renew": "renews by itself", "month_to_month": "goes on month to month", "end": "ends by itself"},
            "deposit_basis": {"labor_only": "a deposit on the work", "one_time_percent": "a deposit on one-time prices",
                              "contract_value_percent": "a deposit on the whole contract", "recurring_periods": "the first period up front"},
            "deposit_period": {"month": "a month at a time", "quarter": "a quarter at a time", "half": "half a year at a time", "year": "a year at a time"}}
_METHODS = {"fixed_price": "fixed price", "hourly": "hourly work", "subscription": "monthly services"}


def number(value) -> str:
    return f"{value:,.2f}".removesuffix(".00")


def _counted(value, one):
    return f"{number(value)} {one}{'' if value == 1 else 's'}"


def _terms(value):
    """Payment terms, by the way of pricing: "40% at signing, then due in 15 days (fixed price)"."""
    said = []
    for key, name in _METHODS.items():
        part = value.get(key) or {}
        ahead = next((part[one] for one in ("deposit_percent", "advance_percent") if part.get(one) is not None), None)
        days = part.get("net_days")
        words = [f"{number(ahead)}% " + ("at signing" if key == "fixed_price" else "in advance") if ahead is not None else "",
                 f"invoices due in {_counted(days, 'day')}" if days else ""]
        if any(words):
            said.append((", ".join(filter(None, words)), name))
    if len({words for words, _ in said}) == 1:
        return said[0][0]  # the same whatever the way of pricing
    return "; ".join(f"{words} ({name})" for words, name in said)


def _row(row):
    amount = row.get("estimate")
    return ", ".join(filter(None, (row.get("milestone"), row.get("scope"), f"${number(amount)}" if type(amount) in (int, float) else None, row.get("notes"))))


def _of(key, value):
    if value is None or value == [] or value == {}:
        return ""
    if key == "default_billing_rate":
        return f"${number(value)} an hour" if value else "Prices are hidden"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        one = next((one for end, one in (("_days", "day"), ("_months", "month"), ("_hours", "hour")) if key.endswith(end)), None)
        return f"{number(value)}%" if key.endswith("_percent") else _counted(value, one) if one else number(value)
    if isinstance(value, str):
        if key == "document_profile":
            return READY_MADE[value].name if value in READY_MADE else value
        return _CHOICES.get(key, {}).get(value, " ".join(value.split()))
    if isinstance(value, list):
        rows = [_row(one) if isinstance(one, dict) and {"milestone", "estimate"} & one.keys() else _of("", one) for one in value]
        return ("; " if any(isinstance(one, dict) for one in value) else ", ").join(filter(None, rows))
    if key == "payment_terms":
        return _terms(value)
    if name := next((value[one] for one in ("name", "title", "number") if isinstance(value.get(one), str) and value[one].strip()), None):
        return name
    return ", ".join(filter(None, (_named(part, one) for part, one in value.items())))


def _named(key, value):
    words = _of(key, value)
    return words and (words if key in _CHOICES else f"{key.replace('_', ' ')}: {words}")


def of(path, value) -> str | None:
    """`path` as in a review: the last part of it says what the value is."""
    key = path.rsplit(".", 1)[-1].partition("[")[0]
    try:
        return _of(key, value).strip() or None
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None  # a review also holds what could not be used, in any form


def like(value, found):
    """What is saved, with only the parts that were found: the days for hourly work say nothing beside a fixed price."""
    if isinstance(value, dict) and isinstance(found, dict):
        return {key: like(part, found[key]) for key, part in value.items() if key in found}
    return value


def part(section, path) -> str:
    """The part of the setup page where a value stands, by the name that the page gives it."""
    if path == kinds.KIND or section == "services.offerings":
        return PARTS["services"]
    return PARTS["prices"] if section == "services.commercial" or path == "proposal.defaults.pricing_method" else PARTS[section.partition(".")[0]]


# The names on the setup page. The first four are what a proposal cannot do without.
PARTS = {"account": "Who signs", "business": "Your business", "services": "Your services", "prices": "How you set your prices",
         "facts": "Rules and facts", "experience": "Past work", "contracts": "Contracts", "proposal": "How your proposals look"}
