"""Runtime configuration for the Proposer MCP server, read from the environment."""

import os
from pathlib import Path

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


def _credential(name: str) -> str:
    path = os.environ.get(name + "_FILE")
    if not path:
        return os.environ.get(name, "")
    try:
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise RuntimeError(f"{name}_FILE is unreadable") from None
    if not value.strip():
        raise RuntimeError(f"{name}_FILE is empty")
    return value


def get_api_key() -> str | None:
    """The machine key this server calls Proposer with (PROPOSER_API_KEY, a `prop_` key made with
    `python -m scripts.api_key create` in backend/), or None for an API that asks for no sign-in."""
    return _credential("PROPOSER_API_KEY").strip() or None


DEFAULT_HTTP_PORT = 8810
MIN_TOKEN_LENGTH = 32


def get_backend_root() -> str:
    """The API base URL with a trailing /api/v1 stripped (no trailing slash): where /health and /openapi.json live."""
    base = get_base_url()
    if base.endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    return base.rstrip("/")


def validate_token(token: str) -> str:
    """Return the token when it is long enough; the error never contains the token."""
    if len(token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(f"PROPOSER_MCP_TOKEN must be set and at least {MIN_TOKEN_LENGTH} characters")
    return token


def get_token() -> str:
    """Bearer token that gates the HTTP endpoint. Never log, echo or return it."""
    return validate_token(_credential("PROPOSER_MCP_TOKEN"))


def get_port() -> int:
    """HTTP listen port (PROPOSER_MCP_PORT, default 8810)."""
    raw = os.environ.get("PROPOSER_MCP_PORT")
    try:
        return int(raw) if raw else DEFAULT_HTTP_PORT
    except ValueError:
        return DEFAULT_HTTP_PORT


def get_allowed_hosts() -> list[str]:
    """Host names the HTTP endpoint answers to (PROPOSER_MCP_ALLOWED_HOSTS, comma separated); always localhost and 127.0.0.1."""
    hosts = ["localhost", "127.0.0.1"]
    for item in os.environ.get("PROPOSER_MCP_ALLOWED_HOSTS", "").split(","):
        item = item.strip()
        if item and item not in hosts:
            hosts.append(item)
    return hosts


def allow_any_host() -> bool:
    """True when PROPOSER_MCP_ALLOWED_HOSTS lists `*`: the Host header is not checked at all (DNS-rebinding protection
    off). Use an explicit host list for deployments that enable OAuth discovery."""
    return any(item.strip() == "*" for item in os.environ.get("PROPOSER_MCP_ALLOWED_HOSTS", "").split(","))


def get_public_url() -> str | None:
    """Public base URL clients use to reach this server (PROPOSER_MCP_PUBLIC_URL, no trailing slash), if set."""
    raw = os.environ.get("PROPOSER_MCP_PUBLIC_URL", "").strip().rstrip("/")
    return raw or None


def get_oauth_secret() -> str:
    return os.environ.get("PROPOSER_MCP_OAUTH_SECRET", "").strip()


def get_consent_url() -> str:
    return os.environ.get("PROPOSER_MCP_CONSENT_URL", "").strip()
