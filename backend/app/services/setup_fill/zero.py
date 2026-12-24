"""An hourly rate of 0, which means "do not show prices". It is a person's choice, and not the same as no rate.

It counts only in a person's own words: a reply in the chat, or a sentence of its own in what they pasted. A 0 that the
reader finds, or that a file or a website gives, is left out. It still waits for a yes then, like every rate."""
import re
import unicodedata

from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, Finding
from app.services.setup_fill.sections import for_scope
from app.services.setup_fill.visible import visible

RATE = "services.commercial.default_billing_rate"
_OFFERINGS = "services.offerings"
LEFT_OUT = "A rate of 0 was left out. Only you can choose not to show prices. To do that, enter 0 as your hourly rate."
_NOT = r"(?:do not|don't|dont)"
_MY = r"(?:any |the |my |our )?"
_SAID = re.compile(rf"(?:please )?(?:(?:i |we )?{_NOT} (?:want to )?show {_MY}(?:prices|pricing)|(?:i |we )?(?:want to )?hide {_MY}(?:prices|pricing)"
                   rf"|no prices|show no prices|prices hidden)(?: please)?")
_PER_HOUR = r"(?: ?(?:/|per |an |a )? ?(?:hour|hr|h))?"
_AMOUNT = re.compile(rf"(?:(?:my|our) (?:hourly )?rate is )?\$? ?(\d{{1,5}}(?:\.\d{{1,2}})?)(?: ?(?:usd|dollars))?{_PER_HOUR}")


def _plain(text):
    text = unicodedata.normalize("NFKC", visible(text)).casefold().replace("\u2019", "'").replace(",", " ")
    return " ".join(text.split()).strip(" .!-*\u2022\"'")


def reply(text):
    """The hourly rate that a whole short reply gives, 0 when it says not to show prices, or None. No reader is needed."""
    if len(text) > 80:
        return None
    if _SAID.fullmatch(plain := _plain(text)):
        return 0.0
    amount = _AMOUNT.fullmatch(plain)
    return float(amount[1]) if amount else None


def as_answer(rate):
    """The same in our format, so that it takes the way of every other answer."""
    return {"format": SETUP_FORMAT, "version": SETUP_VERSION, "services": {"commercial": {"default_billing_rate": rate}}}


def written(text):
    """The sentence of a pasted text that says not to show prices, or None. A 0 by itself says nothing there."""
    for sentence in re.split(r"[\r\n]+|(?<=[.!?;])\s+", text or ""):
        if len(sentence) <= 80 and _SAID.fullmatch(_plain(sentence)):
            return sentence.strip()
    return None


def is_zero(value):
    try:
        return not isinstance(value, bool) and value is not None and float(value) == 0
    except (TypeError, ValueError, OverflowError):
        return False


def _without(item):
    """A service without a rate of 0."""
    if isinstance(item, dict) and is_zero(item.get("default_billing_rate")):
        return {key: value for key, value in item.items() if key != "default_billing_rate"}
    return item


def left_out(document):
    """A document that came in a file, without its rates of 0, and whether it had any."""
    services = document.get("services")
    if not isinstance(services, dict):
        return document, False
    made = dict(services)
    if isinstance(made.get("commercial"), dict):
        made["commercial"] = _without(made["commercial"])
    if isinstance(made.get("offerings"), list):
        made["offerings"] = [_without(item) for item in made["offerings"]]
    return ({**document, "services": made}, True) if made != services else (document, False)


def only_said(findings, sources, texts, scope):
    """The findings of a batch without a rate of 0 that no person wrote, and with the one that a pasted text says."""
    pasted = {source.id for source in sources if source.kind == "paste"}
    result = []
    for one in findings:
        by_person = one.confidence == "provided" and pasted.issuperset(one.source_ids)  # an answer in our format
        if by_person or one.path not in (RATE, _OFFERINGS):
            result.append(one)
        elif one.path == _OFFERINGS:
            result.append(one if (item := _without(one.value)) is one.value else one.model_copy(update={"value": item}))
        elif not is_zero(one.value):
            result.append(one)
    if any(section.id == "services.commercial" for name in scope for section in for_scope(name)):
        result += [Finding(path=RATE, value=0, source_ids=[key], confidence="high", evidence=said)
                   for key in sorted(pasted & set(texts)) if (said := written(texts[key]))]
    return result
