"""Clear a quarantined reviewer only after an operator verifies its upstream call stopped."""

import argparse
import getpass
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import delete
from sqlmodel import Session, select
from app.core.db import engine
from app.core.logging import configure
from app.models.adversarial import ReviewAttempt, ReviewJob, ReviewLease, now
from app.services.adversarial import store
from app.services.adversarial.transport import redact


def main():
    configure()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--confirm-upstream-idle", action="store_true", required=True)
    args = parser.parse_args()
    if not args.profile.startswith("adversary-") or not args.reason.strip():
        parser.error("A reviewer profile and recovery reason are required")
    with Session(engine) as session:
        # Every quarantined lease of the profile: its numbered slots (spec B2) and the bare key from before slots.
        keys = store.quarantined_keys(session, "profile:" + args.profile) + store.scoped_quarantined_keys(
            session, args.profile
        )
        if not keys:
            parser.error(
                "This profile is not quarantined; active leases cannot be cleared"
            )
        attempt = session.exec(
            select(ReviewAttempt)
            .join(ReviewJob)
            .where(ReviewJob.profile == args.profile)
            .order_by(ReviewAttempt.started_at.desc())
        ).first()
        if attempt:
            metadata = json.loads(attempt.metadata_json)
            metadata["operator_recovery"] = {
                "operator": getpass.getuser(),
                "reason": redact(args.reason),
                "at": now().isoformat(),
                "upstream_idle_confirmed": True,
            }
            attempt.metadata_json = json.dumps(metadata)
            session.add(attempt)
        session.execute(
            delete(ReviewLease).where(
                ReviewLease.key.in_(keys), ReviewLease.expires_at >= store.QUARANTINED
            )
        )
        session.commit()
    print(
        f"{args.profile}: quarantine cleared; previous results remain unapproved and auditable."
    )


if __name__ == "__main__":
    main()
