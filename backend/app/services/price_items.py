"""The prices in a service's price table as price items of that service, which a new proposal takes along as quote items.

Nothing becomes an item without a yes of a person, who sees each price with its unit and how often it is due. A price
that is not one firm price ("from", a range, a second amount), one by the hour and one with its hours are never offered:
they stay in the table, which guides the writer.

The answer is kept on the service, with the names it was about, so the question comes once. It stands in a column that
nothing else reads or writes, `thunderstaff_defaults_json`, because the profile columns are written anew with every edit
of a service and the pricing settings go to the writer."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

from sqlmodel import Session, select

from app.models import Campaign
from app.models.quote import CatalogItem, OfferingItem, QuoteLine
from app.schemas.quote import TablePrice, TablePrices
from app.services.estimates import listed

_KEY = "price_items"
SOURCE = "price_table"


@dataclass(frozen=True)
class Answer:
    says: Literal["yes", "no"] | None = None
    names: frozenset[str] = frozenset()


def _stored(offering: Campaign) -> dict:
    try:
        stored = json.loads(offering.thunderstaff_defaults_json or "{}")
    except ValueError:
        return {}
    return stored if isinstance(stored, dict) else {}


def answer(offering: Campaign) -> Answer:
    found = _stored(offering).get(_KEY)
    if not isinstance(found, dict) or found.get("says") not in ("yes", "no"):
        return Answer()
    return Answer(found["says"], frozenset(str(name) for name in found.get("names") or ()))


def _keep(session: Session, offering: Campaign, said: Answer) -> None:
    stored = _stored(offering)
    stored.pop(_KEY, None)
    if said.says:
        stored[_KEY] = {"says": said.says, "names": sorted(said.names)}
    offering.thunderstaff_defaults_json = json.dumps(stored)
    session.add(offering)


def offered(table, service: str) -> tuple[list[TablePrice], list[str]]:
    """The prices of a table that can be items, and the names of the other rows with an amount."""
    prices, left, seen = [], [], set()
    for row in listed.read(table, service):
        if row.billing is None or row.timed or row.name.casefold() in seen:
            left.append(row.name)
        else:
            seen.add(row.name.casefold())
            prices.append(TablePrice(name=row.name, unit_price=float(row.price), unit=row.unit, billing=row.billing))
    return prices, left


_DUE = {"one_time": "", "monthly": " per month", "quarterly": " per quarter", "annual": " per year"}


def agreed(table, prices: Iterable[TablePrice], service: str):
    """The table with what the person changed on the question, so that the guide and the quote say the same."""
    wanted = {price.name.casefold(): price for price in prices}
    changed = []
    was = {price.name.casefold(): price for price in offered(table, service)[0]}
    for row in table:
        name = " ".join(str(row.get("milestone") or service).split())[:200].casefold() if isinstance(row, dict) else None
        price = wanted.get(name)
        if price is not None and name in was and price != was[name] and row.get("estimate") is not None:
            amount = f"${price.unit_price:,.2f}".removesuffix(".00")
            unit = "" if price.unit == "each" else f" per {price.unit}"
            row = {**row, "estimate": price.unit_price, "notes": f"{amount}{unit}{_DUE[price.billing]}"}
        changed.append(row)
    return changed


def _items(session: Session, offering: Campaign) -> dict[str, tuple[OfferingItem, CatalogItem]]:
    rows = session.exec(select(OfferingItem, CatalogItem).join(CatalogItem, CatalogItem.id == OfferingItem.item_id)
                        .where(OfferingItem.offering_id == offering.id).order_by(OfferingItem.position.desc())).all()
    return {item.name.casefold(): (mapping, item) for mapping, item in rows}


def question(session: Session, offering: Campaign) -> TablePrices:
    """The prices to ask about: none after a no, and after a yes only those that came into the table since."""
    prices, left = offered(offering.default_pricing_table_json, offering.name)
    said, there = answer(offering), _items(session, offering)
    new = [] if said.says == "no" else [
        price for price in prices if price.name.casefold() not in there and price.name.casefold() not in said.names]
    return TablePrices(answer=said.says, prices=new, left_out=left if new else [])


def refuse(session: Session, offering: Campaign) -> dict:
    """A no: the table stays a guide, no proposal takes its prices along, and the question does not come back."""
    was, now = answer(offering), Answer("no")
    _keep(session, offering, now)
    return _record([], was, now)


def _record(items: list[dict], was: Answer, now: Answer) -> dict:
    return {"items": items, "was": [was.says, sorted(was.names)], "now": [now.says, sorted(now.names)]}


def answered(session: Session, offering: Campaign, prices: list[TablePrice]) -> None:
    """The answer on the service's own question. An empty list is a no."""
    if not prices:
        refuse(session, offering)
        return
    table = json.loads(offering.default_pricing_table_json or "[]")
    offering.default_pricing_table_json = json.dumps(agreed(table, prices, offering.name), ensure_ascii=False)
    put(session, offering, prices)


def put(session: Session, offering: Campaign, prices: Iterable[TablePrice]) -> dict:
    """Make each price an item of the service, once: one of the same name gets the new price. The other prices of the
    table were left out by the person, so they are answered too. Returns what taking it back needs. Neither this nor
    `take_back` commits."""
    made, was = [], answer(offering)
    names = {*was.names, *(price.name.casefold() for price in offered(offering.default_pricing_table_json, offering.name)[0])}
    scopes = {row.name.casefold(): row.scope for row in listed.read(offering.default_pricing_table_json, offering.name)}
    for price in prices:
        there = _items(session, offering)
        name, position = price.name.casefold(), max((mapping.position for mapping, _ in there.values()), default=-1) + 1
        fields = {"unit": price.unit, "billing": price.billing, "kind": listed.kind(price.billing),
                  "unit_price": Decimal(str(price.unit_price)).quantize(Decimal("0.01"), ROUND_HALF_UP)}
        names.add(name)
        if name in there:
            mapping, item = there[name]
            if all(getattr(item, key) == value for key, value in fields.items()) and mapping.unit_price is None:
                continue
            before = {"item": str(item.id), "price": None if mapping.unit_price is None else str(mapping.unit_price),
                      "fields": {key: str(getattr(item, key)) for key in fields}}
            if _shared(session, item, offering):  # another service keeps its own price
                item = _item(session, offering, price.name, item.description, fields)
                mapping.item_id = item.id
            else:
                for key, value in fields.items():
                    setattr(item, key, value)
                session.add(item)
            mapping.unit_price = None
            session.add(mapping)
        else:
            item, before = _item(session, offering, price.name, scopes.get(name, ""), fields), None
            session.add(OfferingItem(offering_id=offering.id, item_id=item.id, position=position))
        session.flush()
        made.append({"item": str(item.id), "fields": {key: str(value) for key, value in fields.items()}, "before": before})
    now = Answer("yes", frozenset(names))
    _keep(session, offering, now)
    session.flush()
    return _record(made, was, now)


def _item(session: Session, offering: Campaign, name: str, description: str, fields: dict) -> CatalogItem:
    item = CatalogItem(organization_id=offering.organization_id, name=name, description=description, source=SOURCE, **fields)
    session.add(item)
    session.flush()
    return item


def _shared(session: Session, item: CatalogItem, offering: Campaign) -> bool:
    return session.exec(select(OfferingItem.id).where(OfferingItem.item_id == item.id, OfferingItem.offering_id != offering.id)).first() is not None


def _values(fields: dict) -> dict:
    return {key: Decimal(value) if key == "unit_price" else value for key, value in fields.items()}


def take_back(session: Session, offering: Campaign, made: dict) -> None:
    """Undo `put` or `refuse`. An item that a person has changed since stays. Proposals keep the lines they have."""
    for one in made["items"]:
        mapping = session.exec(select(OfferingItem).where(OfferingItem.offering_id == offering.id, OfferingItem.item_id == UUID(one["item"]))).first()
        item = session.get(CatalogItem, UUID(one["item"]))
        if mapping is None or item is None or mapping.unit_price is not None or any(
                getattr(item, key) != value for key, value in _values(one["fields"]).items()):
            continue
        before = one["before"]
        if before is None:
            session.delete(mapping)
            session.flush()
        elif before["item"] == one["item"] or session.get(CatalogItem, UUID(before["item"])) is not None:
            mapping.item_id = UUID(before["item"])
            mapping.unit_price = None if before["price"] is None else Decimal(before["price"])
            session.add(mapping)
            session.flush()
        if before is not None and before["item"] == one["item"]:
            for key, value in _values(before["fields"]).items():
                setattr(item, key, value)
            session.add(item)
        elif not _shared(session, item, offering):
            if session.exec(select(QuoteLine.id).where(QuoteLine.item_id == item.id)).first() is None:
                session.delete(item)
            else:  # a proposal has it, and its line goes on knowing where it is from
                item.active = False
                session.add(item)
    was, now = (Answer(says, frozenset(names)) for says, names in (made["was"], made["now"]))
    if answer(offering) == now:  # nobody has answered again since
        _keep(session, offering, was)
    session.flush()
