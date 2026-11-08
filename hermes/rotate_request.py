#!/usr/bin/env python3
"""Apply the oldest model-rotation request in hermes/state/requests. proposer-model-rotation.path runs this on the
Hermes host whenever that folder is not empty.

Standard library and yaml only (with its siblings rotation.py, harness.py and credentials.py), so any Python that runs
the bootstrap runs this. The host re-checks the request itself: its fields, the profile names and the saved
credentials, then asks the live API (--api-base) for LLM work in flight and refuses (409) on any job or on no clean
answer. A refused request changes neither the override file nor the gateway. The result file carries the
outcome; secret values are never written. One request per run: systemd starts it again while requests remain.
"""

from __future__ import annotations

import argparse
import functools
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
DEFAULT_API_BASE = "http://127.0.0.1:8000"


def main(argv: list[str] | None = None, *, apply=None, in_flight=None, sleep=time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--api-base", default=DEFAULT_API_BASE,
                        help="the live Proposer API, asked for LLM work in flight just before the gateway restarts")
    args = parser.parse_args(argv)
    state = args.repo / "hermes" / "state"
    try:
        result = rotation.process_next(
            state, args.hermes_root, args.repo,
            apply=apply or rotation.bootstrap_apply,
            # Asked just before apply: the backend's check at submit may be minutes old by now.
            in_flight=in_flight or functools.partial(rotation.api_in_flight, args.api_base),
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
