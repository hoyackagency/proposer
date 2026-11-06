"""Whether a Hermes provider already has saved credentials: hermes/credentials.py, re-exported for the backend.

The check lives beside the harness so the host's rotation watcher can run it without the backend's packages. It is
loaded by path, as llm_roles.open_harness loads hermes/harness.py. Values are never returned or logged.
"""

from __future__ import annotations

from app.services import llm_roles

_module = llm_roles.open_hermes_module("credentials")
if _module is None:
    raise ImportError("hermes/credentials.py was not found beside hermes/profiles.yaml")

SECRET_KEYS = _module.SECRET_KEYS
refusal = _module.refusal

__all__ = ["SECRET_KEYS", "refusal"]
