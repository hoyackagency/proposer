"""Runtime configuration for the Proposer MCP server, read from the environment."""

import os

DEFAULT_BASE_URL = "http://localhost:8000/api/v1"
DEFAULT_TIMEOUT_SECONDS = 600.0


def get_base_url() -> str:
    """Base URL of the Proposer REST API (no trailing slash).

    Override with PROPOSER_API_BASE, e.g. http://localhost:8000/api/v1.
    """
    return os.environ.get("PROPOSER_API_BASE", DEFAULT_BASE_URL).rstrip("/")


def get_timeout() -> float:
    """Per-request timeout in seconds. Large by default because proposal writing calls an LLM."""
    raw = os.environ.get("PROPOSER_API_TIMEOUT")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def get_api_key() -> str | None:
    """The machine key this server calls Proposer with (PROPOSER_API_KEY, a `prop_` key made with
    `python -m scripts.api_key create` in backend/), or None for an API that asks for no sign-in."""
    return os.environ.get("PROPOSER_API_KEY", "").strip() or None
