"""Whether a Hermes provider already has saved credentials. Values are never returned or logged.

Standard library only: the host's rotation watcher (hermes/rotate_request.py) runs it without the backend's packages.
The backend reaches it through app/services/hermes_credentials.py, which loads this file by path.
"""

from __future__ import annotations

import json
from pathlib import Path

# Providers whose sign-in is an API key in the secrets file or the profile's own .env.
# OAuth providers (openai-codex, xai-oauth) are saved in auth.json instead.
SECRET_KEYS = {
    "ollama-cloud": ("OLLAMA_API_KEY",),
}


def refusal(provider: str, profiles: list[str], root: Path) -> str | None:
    """None when every selected profile can use `provider` with credentials already on disk."""
    provider = provider.strip()
    root = Path(root)
    if not root.is_dir():
        return "Hermes home was not found, so saved credentials could not be checked."
    if provider == "ollama":
        return None
    keys = SECRET_KEYS.get(provider)
    if keys:
        return _secret_refusal(provider, keys, profiles, root)
    if _auth_saved(root / "auth.json", provider):
        return None
    return f"Credentials are not saved for {provider}."


def _secret_refusal(provider: str, keys: tuple[str, ...], profiles: list[str], root: Path) -> str | None:
    shared = _read_env(root / "secrets" / "hermes-profiles.env")
    if all(shared.get(key, "").strip() for key in keys):
        return None
    missing = []
    for name in profiles:
        env = _read_env(root / "profiles" / name / ".env")
        if not all((shared.get(key) or env.get(key) or "").strip() for key in keys):
            missing.append(name)
    if not missing:
        return None
    listed = ", ".join(keys)
    return f"Credentials are not saved for {provider} on {', '.join(missing)}. {listed} is not saved for those profiles."


def _auth_saved(path: Path, provider: str) -> bool:
    if not path.is_file():
        return False
    try:
        store = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(store, dict):
        return False
    providers = store.get("providers")
    state = providers.get(provider) if isinstance(providers, dict) else None
    if _has_token(state):
        return True
    pool = store.get("credential_pool")
    entry = pool.get(provider) if isinstance(pool, dict) else None
    if isinstance(entry, dict):
        return _has_token(entry)
    if isinstance(entry, list):
        return any(_has_token(item) for item in entry)
    return False


def _has_token(node) -> bool:
    if not isinstance(node, dict):
        return False
    for key in ("access_token", "refresh_token", "api_key"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return True
    tokens = node.get("tokens")
    return isinstance(tokens, dict) and _has_token(tokens)


def _read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    found = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        found[key.strip()] = value.strip().strip('"').strip("'")
    return found
