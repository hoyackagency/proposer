"""Who is calling (NRST-26): northstar-auth, wired to this app's database and its `prop_` machine keys.

With SUPABASE_URL set, ``Caller`` on a route means the request carries a Supabase access token of someone who belongs
to an organization, or one of this app's keys. Reading (GET, HEAD, OPTIONS) takes the role viewer; anything else
takes member. With SUPABASE_URL unset the dependency lets every request through and gives None: the unit suite, a
host dev server and the office host, none of which has the shared ``core`` schema the check reads.

A signed-in caller works in one organization. A membership-bound key can work only on its own Updraft drafts.
Team settings belong to the organization and their writes require an owner.

The settings routes and ``PUT /company-profile`` take ``Owner``: an owner of the organization passes, a member or
viewer gets 403 insufficient_role, and a machine key is never an owner (403 machine_key_read_only): a key reads
settings and cannot change them. With sign-in off every caller passes.

An organization also needs the ``proposer`` app (a platform admin turns it on in ``core.organization_apps``): a
caller of one that lacks it, a key included, gets 403 ``app_not_enabled``. A key is further admitted only while its
workspace's plan includes MCP access (``mcp_access``: both Sales Rep and Founder Edition since spine 0031, OD-2): 403
``feature_not_in_plan`` when no plan or trial is in force (none chosen, or the subscription ended), or 402
``payment_required`` when a failed payment is why, on every request, so a lapse stops the key at once and it works again
when the plan returns. An internal workspace's keys are exempt. Open routes (/health, /openapi.json) and the
signed integration routes (Sales-Funnel-Hub, Conch) are separate auth modes and do not make this check; see
app/api/routes/sales_funnel.py.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from northstar_auth import (
    ROLE_RANK,
    AuthError,
    AuthSettings,
    InsufficientRole,
    NorthstarAuth,
    Plan,
    Principal,
    plan_for,
    scope_to_organization,
)
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import ProgrammingError
from sqlmodel import Session

from app.core import db
from app.core.config import get_settings
from app.services import agent_credentials, oauth_server
from app.services.api_credentials import (
    KEY_PREFIX,
    bound_membership,
    resolve_key,
    resolve_membership,
)

LOGGER = logging.getLogger(__name__)
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
APP_KEY = "proposer"  # core.apps.key: the entitlement an organization needs to use this API
UPDRAFT_WRITES = frozenset({
    ("POST", "clients"), ("PATCH", "clients/{client_id}"),
    ("POST", "proposals"), ("PATCH", "proposals/{proposal_id}"),
    ("POST", "proposals/{proposal_id}/agents/write-from-input"),
    ("POST", "proposals/{proposal_id}/agents/draft/regenerate-section"),
})
PRIVATE_PROPOSAL_WRITES = UPDRAFT_WRITES | frozenset({
    ("DELETE", "proposals/{proposal_id}"),
    ("POST", "proposals/{proposal_id}/agents/write-proposal"),
    ("PATCH", "proposals/{proposal_id}/agents/draft"),
    *(("POST", f"proposals/{{proposal_id}}/documents/{operation}")
      for operation in ("docx", "markdown", "pdf", "check")),
})
MEMBER_OFFERING_WRITES = frozenset({  # the offering routes a member may call; every other offering write needs an owner
    ("POST", "offerings/import-sample"), ("POST", "offerings/{key}/clone"), ("PUT", "offerings/{key}/commercial"),
    ("POST", "offerings/{key}/commercial/validate"), ("POST", "offerings/{key}/quote-preview"),
    ("POST", "offerings/{key}/simulate"),
})
# The planning-scope calculator prices with Hoyack's calibrated planning hours, which stay with the internal
# organization: a client or partner organization gets 403 on these routes (route templates, without the API prefix).
PLANNING_CALCULATOR_ROUTES = frozenset({
    "pricing/planning/catalog", "pricing/planning/quote", "proposals/{proposal_id}/pricing/planning",
})
PLANNING_CALCULATOR_REFUSAL = "The planning calculator is available only to the internal workspace."
# Meeting recordings (the recordings service integration) are internal-workspace only (OD-6): the recordings routes and
# importing a recording as a proposal source. `conch_enabled` stays the deployment switch (503 when off).
RECORDINGS_ROUTE = "proposals/{proposal_id}/recordings"
RECORDING_IMPORT_ROUTE = "proposals/{proposal_id}/sources/recordings"
INTERNAL_ONLY_REFUSAL = "This operation requires an internal workspace."


def is_recordings_route(template: str) -> bool:
    """Whether the route template (without the API prefix and slashes) is a meeting-recordings route."""
    return (template in (RECORDINGS_ROUTE, RECORDING_IMPORT_ROUTE)
            or template.startswith(RECORDINGS_ROUTE + "/"))


def enabled() -> bool:
    return bool(get_settings().supabase_url)


def _connect():
    return db.engine.connect()  # the module engine as it is now, so a test that swaps it is honoured


_ORGANIZATION_KIND = text("select kind from core.organizations where id = :organization_id")
_kinds: dict[UUID, str] = {}  # an organization's kind does not change; only kinds found are kept


def organization_kind(organization_id: UUID) -> str | None:
    """The organization's kind in `core.organizations` (internal, client, partner), or None: sign-in is off, or no
    such organization. It needs only the id, so a background job asks as a request does. A database error propagates."""
    if not enabled():
        return None
    if organization_id in _kinds:
        return _kinds[organization_id]
    with _connect() as connection, connection.begin():
        scope_to_organization(connection, organization_id)
        kind = connection.execute(_ORGANIZATION_KIND, {"organization_id": organization_id}).scalar_one_or_none()
    if kind is not None:
        _kinds[organization_id] = kind
    return kind


_ORGANIZATION_NAME = text("select name from core.organizations where id = :organization_id")


def organization_name(organization_id: UUID) -> str | None:
    """The workspace's name, or None: sign-in is off, or no such organization. Asked on every call: a name can change."""
    if not enabled():
        return None
    with _connect() as connection, connection.begin():
        scope_to_organization(connection, organization_id)
        return connection.execute(_ORGANIZATION_NAME, {"organization_id": organization_id}).scalar_one_or_none()


def is_internal(organization_id: UUID | None) -> bool:
    """Whether the organization is the internal one, or sign-in is off (no organization: the unit suite, a host dev
    server, the office host), so Hoyack's own material (planning calculator, wording) is in reach."""
    return organization_id is None or not enabled() or organization_kind(organization_id) == "internal"


_UNDEFINED_FUNCTION = "42883"  # Postgres: the core function (organization_plan, organization_entitlement) is not there
_plans_missing_logged = False


def organization_plan(organization_id: UUID) -> Plan | None:
    """The plan in force for the organization (northstar-auth, `core.organization_plan`), or None when nothing sets
    one: sign-in is off, or the shared `core` schema is older than the revision that has plans (0015), which is logged
    once. Asked on every call, so a change of plan or of a limit applies to the next request. It needs only the id, so a
    background job and a signed integration ask as a request does. Any other database error propagates."""
    global _plans_missing_logged
    if not enabled():
        return None
    try:
        with _connect() as connection:
            return plan_for(connection, organization_id)
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) != _UNDEFINED_FUNCTION:
            raise
        if not _plans_missing_logged:
            LOGGER.warning("auth.plans_unavailable: core has no organization_plan (older than revision 0015); "
                           "no plan limit is applied")
            _plans_missing_logged = True
        return None


@dataclass(frozen=True)
class EntitledPlan(Plan):
    """The plan in force, with the subscription behind it (`core.organization_entitlement`, spine migration 0024).

    A `Plan` and everything that takes one: ``key``, ``name``, ``limits`` and ``limit(name)``, ``status`` and
    ``current_period_end``. The rest is the subscription's own: the start of the Stripe billing period that ends at
    ``current_period_end``, its trial, and when a payment last failed. All of them are None for a workspace that has
    never subscribed, and for a `core` older than the migration (the plan reader answers then)."""

    subscription_status: str | None = None
    current_period_start: datetime | None = None
    trial_end: datetime | None = None
    trial_used_at: datetime | None = None
    cancel_at_period_end: bool | None = None
    payment_failed_at: datetime | None = None


_ENTITLEMENT = text(
    "select e.plan_key, e.plan_name, e.limits, e.status, e.current_period_end, e.subscription_status, "
    "e.current_period_start, e.trial_end, e.trial_used_at, e.cancel_at_period_end, e.payment_failed_at "
    "from core.organization_entitlement(:organization_id) e"
)
_entitlement_missing_logged = False


def organization_entitlement(organization_id: UUID) -> EntitledPlan | None:
    """The plan in force for the organization and its subscription's billing period: one call to
    `core.organization_entitlement`, so the plan and the status it was read with come from one snapshot. None when
    nothing sets a plan: sign-in is off, or `core` is older than migration 0015. A `core` that has plans but not the
    entitlement function (older than 0024, SQLSTATE 42883) answers with the plan reader's plan and no subscription
    fields, and says so once; Proposer then still starts and counts in the calendar month. Asked on every call, like
    ``organization_plan``; any other database error propagates."""
    global _entitlement_missing_logged
    if not enabled():
        return None
    try:
        with _connect() as connection:
            row = connection.execute(_ENTITLEMENT, {"organization_id": organization_id}).one()
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) != _UNDEFINED_FUNCTION:
            raise
        if not _entitlement_missing_logged:
            LOGGER.warning("auth.entitlement_unavailable: core has no organization_entitlement (older than revision "
                           "0024); the plan is read without its billing period")
            _entitlement_missing_logged = True
        plan = organization_plan(organization_id)
        return None if plan is None else EntitledPlan(
            key=plan.key, name=plan.name, limits=plan.limits, status=plan.status,
            current_period_end=plan.current_period_end)
    return EntitledPlan(
        key=row.plan_key, name=row.plan_name, limits=row.limits, status=row.status,
        current_period_end=row.current_period_end, subscription_status=row.subscription_status,
        current_period_start=row.current_period_start, trial_end=row.trial_end, trial_used_at=row.trial_used_at,
        cancel_at_period_end=row.cancel_at_period_end, payment_failed_at=row.payment_failed_at)


@lru_cache
def get_auth() -> NorthstarAuth:
    settings = get_settings()
    return NorthstarAuth(
        AuthSettings(supabase_url=settings.supabase_url, supabase_jwt_secret=settings.supabase_jwt_secret or None),
        connect=_connect,
        key_resolvers={KEY_PREFIX: resolve_key, oauth_server.ACCESS_PREFIX: oauth_server.resolve_access,
                       agent_credentials.DELEGATED_PREFIX: agent_credentials.resolve_delegated},
    )


def require_caller(request: Request) -> Principal | None:
    """The principal of this request, or None when sign-in is off. Refusals are AuthErrors (401, 403, 409)."""
    if not enabled():
        return None
    northstar = get_auth()
    with agent_credentials.resolving(request):
        principal = northstar.get_principal(request)
    delegation = getattr(request.state, "delegation", None)
    kind = agent_credentials.classify(principal, delegation)
    request.state.credential_kind = kind
    request.state.credential_scopes = delegation.scopes if delegation else ()
    needed = "viewer" if request.method in READ_METHODS else "member"
    if request.method not in READ_METHODS and any(
        request.url.path == f"{get_settings().api_v1_prefix}/{resource}"
        or request.url.path.startswith(f"{get_settings().api_v1_prefix}/{resource}/")
        for resource in ("agent-configs", "adversarial/config",
                         "catalog", "offerings", "campaigns", "msa-templates", "contracts",
                         "offering-templates", "labor-roles", "offering-blueprints")
    ):
        needed = "owner"
        template = request.scope["route"].path.removeprefix(get_settings().api_v1_prefix).strip("/")
        if (request.method, template) in MEMBER_OFFERING_WRITES:
            needed = "member"
    if ROLE_RANK.get(principal.role, 0) < ROLE_RANK[needed]:
        raise InsufficientRole()
    # The organization must have the `proposer` app, for a person and for a machine key alike (AppNotEnabled, 403).
    # The lookup is live, so turning the app off applies to the next request.
    northstar.check_app(principal, APP_KEY)
    if kind in ("org_key", "oauth"):
        # MCP access is a plan feature, judged on every request (not once at issue time): the plan is read live, so a
        # downgrade, a failed payment or a cancellation stops the key now and a return of the entitlement restores it
        # with no new key. An internal workspace's keys (operator and service keys) are exempt (plan_features).
        # OAuth grants and organization keys are MCP access. A key with a person bound (scripts/api_key.py
        # --membership) is an integration key (Updraft): it acts as its person and is not MCP access, so it is not
        # judged here (review M7, D-12).
        from app.core import plan_features

        try:
            plan_features.require(principal.organization_id, plan_features.MCP)
        except plan_features.FeatureNotInPlan as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    route = request.url.path.removeprefix(get_settings().api_v1_prefix).rstrip("/")
    operator_routes = ("/agent-configs", "/adversarial/config", "/adversarial/preflight",
                       "/integrations/fireflies", "/llm")
    if any(route == prefix or route.startswith(prefix + "/") for prefix in operator_routes):
        if route not in ("/llm/usage", "/llm/usage/calls") and organization_kind(principal.organization_id) != "internal":
            raise InsufficientRole(INTERNAL_ONLY_REFUSAL)
    template = request.scope["route"].path.removeprefix(get_settings().api_v1_prefix).strip("/")
    if (delegation and "setup" not in delegation.scopes
            and (template.startswith("setup/autofill") or template == "setup/interview/answer")):
        raise InsufficientRole()
    if template in PLANNING_CALCULATOR_ROUTES and not is_internal(principal.organization_id):
        raise InsufficientRole(PLANNING_CALCULATOR_REFUSAL)
    if is_recordings_route(template) and not is_internal(principal.organization_id):
        raise InsufficientRole(INTERNAL_ONLY_REFUSAL)
    private_only = kind == "membership_key"
    if private_only:
        northstar.check_app(principal, "updraft", needed)
        route = request.scope["route"].path.removeprefix(get_settings().api_v1_prefix).strip("/")
        if request.method not in READ_METHODS and (request.method, route) not in UPDRAFT_WRITES:
            raise InsufficientRole()
    membership_id = membership_role = None
    if principal.person is not None:
        with Session(db.engine) as session:
            if private_only:
                bearer = request.headers["Authorization"].split(None, 1)[1].strip()
                membership = bound_membership(session, bearer, principal.organization_id, principal.person.person_id)
            else:
                membership = resolve_membership(session, principal.organization_id, person_id=principal.person.person_id)
        if membership is None or ROLE_RANK.get(membership.role, 0) < ROLE_RANK[needed]:
            raise InsufficientRole()
        membership_id, membership_role = membership.id, membership.role
    if delegation and (membership_id != delegation.membership or principal.organization_id != delegation.organization
                       or principal.person is None or principal.person.person_id != delegation.person):
        raise InsufficientRole()
    owner_membership_id = membership_id
    if kind == "org_key":
        from app.services.api_credentials import creator_of

        parts = request.headers.get("Authorization", "").split(None, 1)
        if len(parts) == 2:
            with Session(db.engine) as session:
                owner_membership_id = creator_of(session, parts[1].strip())
    request.state.membership_id = membership_id
    request.state.owner_membership_id = owner_membership_id
    # Owner-only reads (including internal pricing) must respect a token's role ceiling as well.
    if delegation and ROLE_RANK[principal.role] < ROLE_RANK[membership_role]:
        membership_role = principal.role
    request.state.membership_role = membership_role
    request.state.membership_key = private_only
    _refuse_another_organizations(request, principal)
    request.state.principal = principal
    return principal


def _refuse_another_organizations(request: Request, principal: Principal) -> None:
    """404 for a proposal_id or client_id, in the path or the query, that is another organization's: the same answer
    as for one that does not exist. Every route under /proposals/{proposal_id} is covered here, whatever it reads or
    writes. Newly created private records carry the verified person's membership."""
    from app.core import tenancy
    from app.models import Client, Proposal

    named = [(model, request.path_params.get(name) or request.query_params.get(name))
             for name, model in (("proposal_id", Proposal), ("client_id", Client))]
    named = [(model, value) for model, value in named if value]
    if not named:
        return
    with Session(db.engine) as session:
        for model, value in named:
            try:
                row_id = UUID(str(value))
            except ValueError:
                continue
            row = session.get(model, row_id)
            if row is None:
                continue
            visible = session.execute(select(model.id).where(
                model.id == row_id,
                tenancy.visibility(model, principal.organization_id, request.state.membership_id,
                                   request.state.membership_key),
            )).scalar_one_or_none()
            if visible is None:
                raise HTTPException(status_code=404, detail=f"{model.__name__} not found")
            if model is Proposal and row.membership_id is not None and request.method not in READ_METHODS:
                path = request.scope["route"].path.removeprefix(get_settings().api_v1_prefix).strip("/")
                if (request.method, path) not in PRIVATE_PROPOSAL_WRITES:
                    raise HTTPException(status_code=409, detail="This workflow is unavailable for private drafts")


Caller = Depends(require_caller)


class MachineKeyReadOnly(AuthError):
    status = 403
    code = "machine_key_read_only"
    default_message = "A machine key can read settings and cannot change them."


def require_owner(principal: Principal | None = Caller, request: Request = None) -> Principal | None:
    """The caller of a settings write: an owner. None when sign-in is off, where every caller passes."""
    if principal is None:
        return None
    if principal.via == "api_key":
        if request is None or getattr(request.state, "credential_kind", None) not in ("delegated", "oauth"):
            raise MachineKeyReadOnly()
        route = request.scope["route"].path.removeprefix(get_settings().api_v1_prefix).strip("/")
        if (request.state.membership_role != "owner" or "setup" not in request.state.credential_scopes
                or route.split("/")[0] in {"api-keys", "adversarial"}):
            raise InsufficientRole()
    if principal.role != "owner":
        raise InsufficientRole("Only an owner of the organization can change settings.")
    return principal


Owner = Depends(require_owner)


def granting_person(principal: Principal | None) -> tuple[bool, str | None]:
    """(whether the caller is a person who may give money away, their name). With sign-in off every caller is allowed and
    recorded as such. A key never is, not even one made from a person's own sign-in (it arrives as api_key)."""
    if principal is None:
        return True, "Sign-in is off"
    if principal.via != "user" or principal.person is None:
        return False, None
    return True, principal.person.display_name


def is_member(principal: Principal | None, request: Request, least: str = "member") -> bool:
    """Whether the caller ranks at least member, or `least`: sign-in off, or the lower of the principal's role and the
    resolved membership's role (a person's, or a membership-bound key's) is that role or a higher one."""
    if principal is None:
        return True
    roles = [principal.role]
    membership_role = getattr(request.state, "membership_role", None)
    if membership_role is not None:
        roles.append(membership_role)
    return min(ROLE_RANK.get(role, 0) for role in roles) >= ROLE_RANK[least]


def require_member(request: Request, principal: Principal | None = Caller) -> Principal | None:
    """The reader of an offering's commercial configuration: a member or an owner. None when sign-in is off."""
    if not is_member(principal, request):
        raise InsufficientRole("Only a member or an owner of the organization can read an offering's commercial configuration.")
    return principal


Member = Depends(require_member)


def require_history_reader(principal: Principal | None = Caller) -> Principal | None:
    """The caller of a read of the change history: an owner, never a key. The refusal says "read", not "change"."""
    if principal is None:
        return None
    if principal.via == "api_key" or principal.role != "owner":
        raise InsufficientRole("Only an owner of the organization can read the change history.")
    return principal


HistoryReader = Depends(require_history_reader)


def sees_internal_pricing(principal: Principal | None, request: Request) -> bool:
    """Whether the caller may read the internal pricing values: sign-in off, an organization-wide machine key, or an
    owner. A membership-bound key acts as its person, so it sees them only when that membership (which require_caller
    resolved and left on ``request.state``) is an owner's: a member's or a viewer's key is refused them, as that person
    is in the browser."""
    if principal is None:
        return True
    if principal.via == "api_key":
        return principal.person is None or getattr(request.state, "membership_role", None) == "owner"
    return principal.role == "owner"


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
    """FastAPI's `detail` shape, which the UI and the MCP server already read, plus `error` (the same message, the key
    the spine contract and northstar-auth use), the code and what goes with it (a 409 organization_required lists the
    caller's organizations)."""
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    return JSONResponse({"detail": error.message, "error": error.message, "code": error.code, **error.extra},
                        status_code=error.status, headers=headers)


def install_error_handler(app: FastAPI) -> None:
    app.add_exception_handler(AuthError, _refusal)
