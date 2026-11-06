#!/usr/bin/env python3
"""Apply one model-rotation request from hermes/rotation-inbox. The host path unit runs this.

Credentials are checked here. A provider that is not already signed in does not change the override file
or the gateway. The result file carries the outcome. Secret values are never written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))

from app.schemas.model_bindings import SaveBindings  # noqa: E402
from app.services.model_bindings import BindingsError  # noqa: E402
from app.services.model_rotation import apply_with_bootstrap, rotate  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--repo", type=Path, default=REPO)
    args = parser.parse_args(argv)
    inbox = args.repo / "hermes" / "rotation-inbox"
    request_path = inbox / "request.json"
    result_path = inbox / "result.json"
    if not request_path.is_file():
        return 0
    try:
        request = json.loads(request_path.read_text())
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(request, dict) or not request.get("profiles"):
        return 0
    request_id = str(request.get("id") or "")
    existing = _read(result_path)
    if isinstance(existing, dict) and existing.get("id") == request_id and request_id:
        return 0
    try:
        payload = SaveBindings(
            profiles=list(request["profiles"]),
            model=str(request.get("model") or ""),
            provider=str(request.get("provider") or ""),
            base_url=str(request.get("base_url") or ""),
            reasoning_effort=str(request.get("reasoning_effort") or ""),
        )
        outcome = rotate(payload, directory=args.repo / "hermes", root=args.hermes_root, apply=apply_with_bootstrap)
        message = outcome.get("rotation", {}).get("message") or "Rotated."
        _write(result_path, {"id": request_id, "ok": True, "status": 200, "message": message})
    except BindingsError as exc:
        _write(result_path, {"id": request_id, "ok": False, "status": exc.status, "message": str(exc)})
    except Exception as exc:  # a watcher must record the failure instead of leaving the API waiting
        _write(result_path, {"id": request_id, "ok": False, "status": 502, "message": f"The gateway was not updated. {exc}"})
    return 0


def _read(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _write(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


if __name__ == "__main__":
    raise SystemExit(main())
