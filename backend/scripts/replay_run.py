"""Replay a stored engine run and print the result as JSON. Exit 0 only when the outputs are reproduced."""

import argparse
import dataclasses
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlmodel import Session

from app.core.config import get_settings
from app.core.db import make_engine
from app.estimation.canonical import canonical_json
from app.models.engine_run import EngineRun
from app.services.estimation_evidence.replay import replay_run


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--database-url", default=None)
    args = parser.parse_args(argv)
    engine = make_engine(args.database_url or get_settings().database_url)
    with Session(engine) as session:
        run = session.get(EngineRun, UUID(args.run_id))
        if run is None:
            print(canonical_json({"status": "not_found", "reason": "engine run not found"}))
            return 1
        try:
            result = replay_run(session, run.proposal_id, run.id)
        except Exception as exc:  # report, never a traceback
            print(canonical_json({"status": "not_replayable", "reason": f"{type(exc).__name__}: {exc}"}))
            return 1
    print(canonical_json(dataclasses.asdict(result)))
    return 0 if result.status == "reproduced" else 1


if __name__ == "__main__":
    sys.exit(main())
