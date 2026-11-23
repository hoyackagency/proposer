"""The platform status key: the one credential that opens /api/v1/integrations/status (app/api/routes/integration_status.py).

The fleet delivers it to the platform API and to Proposer (PROPOSER_STATUS_KEY_FILE). It is not a sign-in: a person's
Supabase token and a `prop_` machine key are refused here, and the routes it opens take no `Caller`, so they do not
check the `proposer` app either (key status is a fleet-wide question, asked by the platform). It is read through a
LiveSecret, so a rotated key is seen on the next request. It has no Settings field, so a missing or empty file never
stops startup: the routes then answer 404, as if they did not exist.

The key is also the HMAC key of the fingerprints the status route reports (app/services/integration_status.py).
"""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

from app.core.live_secrets import LiveSecret

STATUS_KEY = LiveSecret("proposer_status_key")  # reads PROPOSER_STATUS_KEY_FILE


def require_status_key(request: Request) -> str:
    """The status key, once the request's bearer matches it. 404 when no key is configured; 401 on any mismatch."""
    key = STATUS_KEY.value()
    if not key:
        raise HTTPException(status_code=404, detail="Not Found")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), key.encode()):
        raise HTTPException(status_code=401, detail="Invalid status key", headers={"WWW-Authenticate": "Bearer"})
    return key
