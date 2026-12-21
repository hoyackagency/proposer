"""GET /session: who the API takes this caller for (NRST-26). The UI asks it once signed in."""

from fastapi import APIRouter, Request
from northstar_auth import Principal

from app.core.auth import Caller

router = APIRouter(tags=["session"])


@router.get("/session")
def read_session(request: Request, principal: Principal | None = Caller) -> dict:
    """`auth` is "off" when sign-in is not configured. Otherwise the organization this request is for, the caller's
    role in it, and the person (none for a machine key)."""
    if principal is None:
        return {"auth": "off"}
    person = principal.person
    return {
        "auth": "on",
        **({"credential": request.state.credential_kind, "scopes": request.state.credential_scopes}
           if getattr(request.state, "credential_kind", None) in ("delegated", "oauth") else {}),
        "via": principal.via,
        "role": principal.role,
        "organization": {"id": str(principal.organization_id), "slug": principal.organization_slug},
        "person": None if person is None else {
            "id": str(person.person_id), "email": person.email, "display_name": person.display_name,
        },
    }
