"""Who is calling (NRST-26): northstar-auth, wired to this app's database and its `prop_` machine keys.

With SUPABASE_URL set, ``Caller`` on a route means the request carries a Supabase access token of someone who belongs
to an organization, or one of this app's keys. Reading (GET, HEAD, OPTIONS) takes the role viewer; anything else
takes member. With SUPABASE_URL unset the dependency lets every request through and gives None: the unit suite, a
host dev server and the office host, none of which has the shared ``core`` schema the check reads.

What this does not do yet: Proposer's own tables carry no organization, so every signed-in member of any organization
sees the same clients and proposals. Until they do, keep the Supabase project invitation-only.
"""

import logging
from functools import lru_cache

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from northstar_auth import ROLE_RANK, AuthError, AuthSettings, InsufficientRole, NorthstarAuth, Principal
from sqlalchemy import Engine

from app.core import db
from app.core.config import get_settings
from app.services.api_credentials import KEY_PREFIX, resolve_key

LOGGER = logging.getLogger(__name__)
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def enabled() -> bool:
    return bool(get_settings().supabase_url)


def _connect():
    return db.engine.connect()  # the module engine as it is now, so a test that swaps it is honoured


@lru_cache
def get_auth() -> NorthstarAuth:
    settings = get_settings()
    return NorthstarAuth(
        AuthSettings(supabase_url=settings.supabase_url, supabase_jwt_secret=settings.supabase_jwt_secret or None),
        connect=_connect,
        key_resolvers={KEY_PREFIX: resolve_key},
    )


def require_caller(request: Request) -> Principal | None:
    """The principal of this request, or None when sign-in is off. Refusals are AuthErrors (401, 403, 409)."""
    if not enabled():
        return None
    principal = get_auth().get_principal(request)
    needed = "viewer" if request.method in READ_METHODS else "member"
    if ROLE_RANK.get(principal.role, 0) < ROLE_RANK[needed]:
        raise InsufficientRole()
    request.state.principal = principal
    return principal


Caller = Depends(require_caller)


def check_configuration(engine: Engine) -> None:
    """Refuse to start half-configured; say so once when the API is open. The lifespan calls it before init_db."""
    settings = get_settings()
    if not settings.supabase_url:
        if settings.auth_required:
            raise RuntimeError("AUTH_REQUIRED is true and SUPABASE_URL is not set: refusing to start with an open API")
        LOGGER.warning("auth.off SUPABASE_URL is not set: every /api/v1 route is open to whoever can reach it")
        return
    if engine.dialect.name != "postgresql":
        raise RuntimeError("SUPABASE_URL is set, so sign-in is on, but DATABASE_URL is not a Postgres with the shared "
                           "`core` schema; unset SUPABASE_URL to run without sign-in")
    LOGGER.info("auth.on issuer=%s/auth/v1", settings.supabase_url.rstrip("/"))


def _refusal(_request: Request, error: AuthError) -> JSONResponse:
    """FastAPI's `detail` shape, which the UI and the MCP server already read, plus the code and what goes with it
    (a 409 organization_required lists the caller's organizations)."""
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    return JSONResponse({"detail": error.message, "code": error.code, **error.extra},
                        status_code=error.status, headers=headers)


def install_error_handler(app: FastAPI) -> None:
    app.add_exception_handler(AuthError, _refusal)
