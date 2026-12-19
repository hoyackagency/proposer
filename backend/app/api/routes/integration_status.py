"""Key status for the platform API: GET /integrations/status and POST /integrations/status/{integration}/test.

Auth policy: only the platform status key opens these routes (app/core/status_key.py). They take no `Caller`, so a
person's sign-in or a `prop_` machine key is refused with 401, and they do not check that an organization has the
`proposer` app: the keys are fleet-wide. With no status key configured they answer 404. The public gateway path
`/api/proposer/v1/integrations/status` is closed in nginx too (northstar-fe deploy/desktop/nginx.conf).

No route here returns a key value, a prefix of one or a provider's reply; fingerprints go only to the platform API.
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from app.core.live_secrets import FileState
from app.core.status_key import require_status_key
from app.services import integration_status
from app.services.integration_status import IntegrationId, TestResult

router = APIRouter(prefix="/integrations/status", tags=["integration-status"])


class IntegrationReport(BaseModel):
    id: IntegrationId
    file: FileState
    file_modified_at: datetime | None
    file_fingerprint: str | None
    loaded_fingerprint: str | None
    reloads_on_change: bool


class ComfyProvider(BaseModel):
    provider: Literal["cloud", "local"]
    state: Literal["configured", "no-route"]


class IntegrationStatus(BaseModel):
    process_started_at: datetime
    integrations: list[IntegrationReport]
    comfy: ComfyProvider | None = None


class IntegrationTest(BaseModel):
    id: str
    result: TestResult


@router.get("", operation_id="integrationStatus", response_model=IntegrationStatus)
def integration_status_report(response: Response, status_key: str = Depends(require_status_key)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return integration_status.report(status_key)


@router.post("/{integration}/test", operation_id="integrationTest", response_model=IntegrationTest)
def integration_test(integration: str, response: Response,
                     _status_key: str = Depends(require_status_key)) -> IntegrationTest:
    result = integration_status.run_test(integration)
    if result is None:
        raise HTTPException(status_code=404, detail="No such integration")
    response.headers["Cache-Control"] = "no-store"
    return IntegrationTest(id=integration, result=result)
