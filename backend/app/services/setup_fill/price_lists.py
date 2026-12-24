"""The prices of services that wait for a yes, as one question for each price list instead of one for each service.

Lists that give different prices for the same service are one question with a choice, so that several lists are never
mixed into one. Every answer decides all prices of a list, so there are never more questions than lists."""
from collections import Counter

from app.schemas.setup_fill import PriceList, PriceQuestion, ServicePrices
from app.services import price_items

_PRICES = (".pricing_table", ".default_billing_rate")


def _open(review):
    return [field for section in review.sections if section.id == "services.offerings" for field in section.fields
            if field.path.endswith(_PRICES) and field.decision is None and field.source_ids and field.origin != "guess"
            and field.hold not in (None, "whose")]  # whose it is comes first


NO_NAME = "This service"


def _quotes(review, one, said):
    """What of this list can be on quotes. The hourly rate never is: it is the price of the hours."""
    names = {field.path: field.proposed.get("name") for section in review.sections if section.id == "services.offerings"
             for field in section.fields if isinstance(field.proposed, dict)}
    result = []
    for path in one.paths:
        if not path.endswith(".pricing_table"):
            continue
        service = str(names.get(path.rpartition(".")[0]) or NO_NAME)
        prices, left = price_items.offered(said[path], service)
        if prices or left:
            result.append(ServicePrices(path=path, service=service, prices=prices, left_out=left))
    return result


def questions(review) -> list[PriceQuestion]:
    # Each price with the sources that say it: (field, value, sources, whether another list says something else).
    said = [(field, option.value, option.source_ids, True) for field in _open(review) for option in field.options]
    said += [(field, field.proposed, field.source_ids, False) for field in _open(review) if not field.options]
    counts = Counter(key for _, _, sources, _ in said for key in sources)
    lists, values = {}, {}
    for field, value, sources, disputed in said:
        # Said by several sources: it counts once, for the longest list.
        key = min(sources, key=lambda one: (-counts[one], one))
        one = lists.setdefault(key, PriceList(source_id=key, prices=0, paths=[]))
        if field.path in one.paths:
            continue  # one source with two prices for it. The first is shown, and the service's own card has both.
        one.paths.append(field.path)
        values.setdefault(key, {})[field.path] = value
        one.prices += len(value) if isinstance(value, list) else 1
        one.replaces += field.status == "differs"
        if disputed:
            one.edits[field.path] = value
    for key, one in lists.items():
        one.quotes = _quotes(review, one, values[key])
    result = []
    for _, one in sorted(lists.items()):
        same = [question for question in result if set(question.paths) & set(one.paths)]
        joined = [part for question in same for part in question.lists] + [one]
        paths = list(dict.fromkeys(path for part in joined for path in part.paths))
        result = [question for question in result if question not in same] + [PriceQuestion(lists=joined, paths=paths)]
    return sorted(result, key=lambda question: question.lists[0].source_id)
