#!/usr/bin/env python3
"""Apply the oldest model-rotation request in hermes/state/requests. proposer-model-rotation.path runs this on the
Hermes host whenever that folder is not empty.

Standard library and yaml only (with its siblings rotation.py, harness.py and credentials.py), so any Python that runs
the bootstrap runs this. The host re-checks the request itself: its fields, the profile names and the saved
credentials. A refused request changes neither the override file nor the gateway. The result file carries the
outcome; secret values are never written. One request per run: systemd starts it again while requests remain.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def _load_rotation():
    # By path, beside this file: no package, no sys.path change, so it runs the same as a script or an import.
    spec = importlib.util.spec_from_file_location("_proposer_rotation", HERE / "rotation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rotation = _load_rotation()
IDLE_WAIT_SECONDS = 5


def nothing_in_flight() -> list[str]:
    """The host's own in-flight check. The backend refuses while a review is queued or running before it queues."""
    return []


def main(argv: list[str] | None = None, *, apply=None, in_flight=None, sleep=time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--repo", type=Path, default=REPO)
    args = parser.parse_args(argv)
    state = args.repo / "hermes" / "state"
    try:
        result = rotation.process_next(
            state, args.hermes_root, args.repo,
            apply=apply or rotation.bootstrap_apply,
            in_flight=in_flight or nothing_in_flight,
        )
    except rotation.UnsafeState as error:
        # Nothing was read or written in a suspect folder, so no result is left for the UI either.
        print(f"rotation refused: {error}", file=sys.stderr)
        sleep(IDLE_WAIT_SECONDS)
        return 1
    if result is None:
        # Nothing done (another process holds the request, or only leftovers were cleared). Pause so the path unit
        # does not start this again at once.
        sleep(IDLE_WAIT_SECONDS)
        return 0
    outcome = "applied" if result["ok"] else "refused"
    print(f"rotation {outcome} ({result['status']}): {result['message']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
