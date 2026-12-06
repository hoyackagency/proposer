from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from northstar_auth import Principal
from sqlmodel import Session

from app.core.auth import Caller
from app.core.config import get_settings
from app.core.db import get_session
from app.services.offer_templates import Refusal

SessionDep = Annotated[Session, Depends(get_session)]


def install_refusal_handler(app: FastAPI) -> None:
    @app.exception_handler(Refusal)
    def _refused(_request, e: Refusal) -> JSONResponse:
        return JSONResponse(jsonable_encoder({"detail": e.detail, "code": e.code, **e.extra}), status_code=e.status)


def require_offer_templates(_principal: Principal | None = Caller) -> None:
    # Caller comes first, so a signed-out request is asked to sign in before it learns whether the feature is on.
    if not get_settings().offer_templates_enabled:
        raise Refusal(404, "Offer templates are not enabled.", "offer_templates_disabled")


OfferTemplates = Depends(require_offer_templates)
