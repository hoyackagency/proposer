"""Link Proposer clients to the shared `core.accounts` table (NRST-17).

`core` is owned by the northstar-spine repo. Proposer only reads it and adds a company
the first time it sees its domain. A company is "known" when it has a domain (the
client's website): names are not unique, so a client with a name and no website stays
unlinked.

Linking is best effort. A client is still created when the lookup fails or when the
database has no `core` schema (SQLite in the tests, an old local database).
"""

from __future__ import annotations

import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://")
_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

# One round trip: insert the company if its domain is new, then return the id either
# way. The second branch reads the row that was already there; the first returns the
# row this statement just inserted.
_FIND_OR_CREATE = text(
    """
    WITH ins AS (
        INSERT INTO core.accounts (name, domain)
        VALUES (:name, :domain)
        ON CONFLICT (domain) DO NOTHING
        RETURNING id
    )
    SELECT id FROM ins
    UNION ALL
    SELECT id FROM core.accounts WHERE domain = :domain
    LIMIT 1
    """
)


def normalize_domain(value: str | None) -> str | None:
    """Reduce a domain, website or URL to the bare lowercase host `core.accounts` stores."""
    if not value:
        return None
    host = _SCHEME.sub("", value.strip().lower())
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1].split(":", 1)[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host if _DOMAIN.match(host) else None


def resolve_account_id(
    session: Any,
    *,
    name: str | None,
    domain: str | None,
    cache: dict[str, UUID | None] | None = None,
) -> UUID | None:
    """Return the `core.accounts` id for a company, creating the account if it is new.

    Returns None when the company has no usable domain or the lookup cannot run.
    Pass the same `cache` dict across a batch to look each domain up once.
    """
    key = normalize_domain(domain)
    if key is None:
        return None
    if cache is not None and key in cache:
        return cache[key]

    account_id = _find_or_create(session, name=(name or "").strip() or key, domain=key)
    if cache is not None:
        cache[key] = account_id
    return account_id


def _find_or_create(session: Any, *, name: str, domain: str) -> UUID | None:
    get_bind = getattr(session, "get_bind", None)
    begin_nested = getattr(session, "begin_nested", None)
    if not callable(get_bind) or not callable(begin_nested):
        return None
    try:
        if get_bind().dialect.name != "postgresql":
            return None
        # A savepoint keeps a failure here from aborting the caller's transaction.
        with session.no_autoflush, begin_nested():
            row = session.execute(_FIND_OR_CREATE, {"name": name, "domain": domain}).first()
    except SQLAlchemyError:
        logger.warning("core.accounts lookup failed for domain %s", domain, exc_info=True)
        return None
    return row[0] if row else None
