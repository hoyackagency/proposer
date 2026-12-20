"""What the platform API may know about Proposer's two provider keys: the state of each key file, an HMAC fingerprint
of the file's value and of the value in effect, and whether the key works at the provider. Never a value.

The fingerprint is keyed on the platform status key, so only the platform API (which holds that key and fingerprints
the value it wrote the same way) can compare it. The spine computes it with the same algorithm
(northstar-spine services/platform-api, keys/fingerprint.py); the shared vectors are pinned in both test suites.

A provider test answers one word. The provider's reply is never relayed, logged or quoted: it may echo the key.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.core.live_secrets import FIREFLIES, comfy_cloud_secret

PROCESS_STARTED_AT: datetime = datetime.now(timezone.utc)

LOG = logging.getLogger(__name__)

TestResult = Literal["working", "refused", "unreachable", "not_set", "no_route"]
IntegrationId = Literal["fireflies", "comfy-cloud"]

_FINGERPRINT_CONTEXT = b"northstar-key-fingerprint/v1\x00"
_TEST_TIMEOUT_SECONDS = 10.0
LOCAL_TEST_TIMEOUT_SECONDS = 3.0
_RAILWAY_MARKERS = ("RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID")
COMFY_NO_ROUTE_WARNING = (
    "comfy.provider local has no route from Railway: COMFY_PROVIDER=local needs the /comfy/ edge route, a "
    "per-environment token and the allow-list proxy (not built yet, Phase 10.1 D-08 deferred); covers will fail until "
    "then, so keep COMFY_PROVIDER=cloud"
)
_FIREFLIES_PROBE = "query { user { user_id } }"


def key_fingerprint(status_key: str, key_id: str, value: str) -> str:
    message = _FINGERPRINT_CONTEXT + key_id.encode() + b"\x00" + value.encode()
    return hmac.new(status_key.encode(), message, hashlib.sha256).hexdigest()


def report(status_key: str) -> dict[str, Any]:
    """The body of GET /integrations/status, with Fireflies first and Comfy Cloud second."""
    integrations = []
    integrations_and_keys = (("fireflies", FIREFLIES), ("comfy-cloud", comfy_cloud_secret()))
    for key_id, secret in integrations_and_keys:
        snapshot = secret.snapshot()
        integrations.append({
            "id": key_id,
            "file": snapshot.file,
            "file_modified_at": snapshot.file_modified_at,
            "file_fingerprint": _fingerprint(status_key, key_id, snapshot.file_value),
            "loaded_fingerprint": _fingerprint(status_key, key_id, snapshot.loaded_value),
            # A mounted file is re-read when it changes (app/core/live_secrets.py); a key from the environment is not.
            "reloads_on_change": snapshot.file != "not_mounted",
        })
    return {"process_started_at": PROCESS_STARTED_AT, "integrations": integrations, "comfy": comfy_provider_status()}


def _on_railway() -> bool:
    return any(os.environ.get(name) for name in _RAILWAY_MARKERS)


def _lan_only(url: str) -> bool:
    """A host Railway cannot reach without the deferred edge route: a private, loopback or link-local address, a
    single-label name (a compose service) or a .local/.lan name. Public names (an edge URL) are not flagged."""
    host = (urlsplit(url).hostname or "").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan"))
    return address.is_private or address.is_loopback or address.is_link_local


def _local_without_route() -> bool:
    settings = get_settings()
    return not settings.comfyui_cloud and _on_railway() and _lan_only(settings.comfyui_url)


def comfy_provider_status() -> dict[str, str]:
    """The selected Comfy provider and whether it has a route; never the URL or the key."""
    provider = "cloud" if get_settings().comfyui_cloud else "local"
    return {"provider": provider, "state": "no-route" if _local_without_route() else "configured"}


def warn_comfy_route() -> None:
    """One loud start-up line when COMFY_PROVIDER=local points at a LAN host Railway cannot reach (D-08 deferred)."""
    if _local_without_route():
        LOG.warning(COMFY_NO_ROUTE_WARNING)


def _fingerprint(status_key: str, key_id: str, value: str | None) -> str | None:
    return None if value is None else key_fingerprint(status_key, key_id, value)


def run_test(integration: str, *, transport: httpx.BaseTransport | None = None) -> TestResult | None:
    """The provider test for the key in effect now; None for an integration that is not offered. For Comfy the
    selected provider decides: cloud asks /api/user with the key, local reads the base URL with no key, and a local
    provider with no route from Railway answers no_route without a network call."""
    options = {"transport": transport} if transport is not None else {}
    if integration == "fireflies":
        return test_fireflies(FIREFLIES.value(), **options)
    if integration == "comfy-cloud":
        if get_settings().comfyui_cloud:
            return test_comfy_cloud(comfy_cloud_secret().value(), **options)
        if _local_without_route():
            return "no_route"
        return test_comfy_local(**options)
    return None


def test_comfy_local(*, transport: httpx.BaseTransport | None = None) -> TestResult:
    """A keyless read of the local ComfyUI base URL; the cloud key never goes to a local host."""
    try:
        with httpx.Client(timeout=LOCAL_TEST_TIMEOUT_SECONDS, transport=transport) as client:
            response = client.get(get_settings().comfyui_url + "/")
    except httpx.HTTPError:
        return "unreachable"
    return "working" if response.status_code == 200 else "unreachable"


def test_fireflies(key: str | None, *, transport: httpx.BaseTransport | None = None) -> TestResult:
    """Asks Fireflies who the key belongs to. Fireflies reports a bad key as 401 or as a GraphQL error."""
    if not key:
        return "not_set"
    try:
        with httpx.Client(timeout=_TEST_TIMEOUT_SECONDS, transport=transport) as client:
            response = client.post(get_settings().fireflies_graphql_url, json={"query": _FIREFLIES_PROBE},
                                   headers={"Authorization": f"Bearer {key}"})
            if response.status_code in (401, 403):
                return "refused"
            if response.status_code != 200:
                return "unreachable"
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        return "unreachable"
    if not isinstance(payload, dict):
        return "unreachable"
    if payload.get("errors"):
        return "refused"
    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    return "working" if isinstance(user, dict) and user.get("user_id") else "unreachable"


def test_comfy_cloud(key: str | None, *, transport: httpx.BaseTransport | None = None) -> TestResult:
    """Asks Comfy Cloud for the key's user, with the same X-API-Key header the visuals client sends."""
    if not key:
        return "not_set"
    url = get_settings().comfyui_url + "/api/user"
    try:
        with httpx.Client(timeout=_TEST_TIMEOUT_SECONDS, transport=transport) as client:
            response = client.get(url, headers={"X-API-Key": key})
    except httpx.HTTPError:
        return "unreachable"
    if response.status_code in (401, 403):
        return "refused"
    return "working" if response.status_code == 200 else "unreachable"
