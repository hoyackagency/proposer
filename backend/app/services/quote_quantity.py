"""Whether a person has said how many of a price per unit a proposal has.

A price "per phone" comes onto a proposal from its service with quantity 1, because nobody has said how many. The basis of
the line says where it came from, and gets a mark once a person saves a quantity: 1 can be the right number too."""

SAVED = " (quantity saved)"
# "each" is what a price without a unit gets, and the others are the price of the whole thing or of a time.
_NOT_COUNTED = {"", "each", "flat", "fixed", "one time", "one-time", "project", "job", "service", "package", "month", "quarter", "year"}


def basis_of(offering_key: str) -> str:
    return f"offering:{offering_key}"


def is_from(basis: str, offering_key: str) -> bool:
    """The line came from this service, whether or not a person has said how many since."""
    return basis.removesuffix(SAVED) == basis_of(offering_key)


def check_quantity(line) -> bool:
    """A price per unit from a service, still at the quantity of 1 it came with, that nobody has saved a quantity for."""
    return (line.quantity_basis.startswith("offering:") and not line.quantity_basis.endswith(SAVED)
            and line.quantity == 1 and line.unit.strip().casefold() not in _NOT_COUNTED)


def saved(basis: str) -> str:
    return basis + SAVED if basis.startswith("offering:") and not basis.endswith(SAVED) else basis
