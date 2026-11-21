"""The Proposer machine key the host jobs (codex_failover.py, rotation.py) call the API with.

Sign-in is on, so every API call needs `Authorization: Bearer prop_...`. Standard library only, like its callers.
The key comes from PROPOSER_API_KEY, else from the file PROPOSER_API_KEY_FILE names, else from
~/.config/northstar/proposer-keys/host-jobs.txt (mode 0600, made with `python -m scripts.api_key create --name
host-jobs` in backend/). The file may hold the create command's whole output: the first `prop_` key in it is used.
No key found means no header, which an API with sign-in off accepts. The key is never printed or logged.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_KEY_FILE = Path.home() / ".config" / "northstar" / "proposer-keys" / "host-jobs.txt"
_KEY = re.compile(r"prop_[A-Za-z0-9_-]{40}")


def find_key(environ: dict[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    direct = env.get("PROPOSER_API_KEY", "").strip()
    if direct:
        return direct
    path = Path(env.get("PROPOSER_API_KEY_FILE", "").strip() or DEFAULT_KEY_FILE)
    try:
        text = path.read_text()
    except OSError:
        return None
    match = _KEY.search(text)
    return match.group(0) if match else None


def auth_headers(environ: dict[str, str] | None = None) -> dict[str, str]:
    key = find_key(environ)
    return {"Authorization": f"Bearer {key}"} if key else {}
