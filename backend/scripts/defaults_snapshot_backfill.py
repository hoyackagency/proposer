"""Give every proposal that has no defaults snapshot the defaults that apply to its organization today (spec 7.5).
Run in backend/ with the app's DATABASE_URL, after revision 0026:

    python -m scripts.defaults_snapshot_backfill [--dry-run | --check]

Proposals that already have a snapshot are not touched, so running it again fills none. --dry-run counts the rows and
changes nothing; --check changes nothing and exits 1 while any proposal has no snapshot.
"""

import argparse

from sqlmodel import Session

from app.core import db
from app.services.defaults_snapshot import backfill, unfilled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.defaults_snapshot_backfill",
                                     description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="count the rows and change nothing")
    mode.add_argument("--check", action="store_true", help="count the proposals with no snapshot; exit 1 if any")
    args = parser.parse_args(argv)
    with Session(db.engine) as session:  # unscoped: it sees every organization's proposals
        if args.check:
            count = unfilled(session)
            print(f"unfilled: {count}")
            return 1 if count > 0 else 0
        result = backfill(session, dry_run=args.dry_run)
    print(f"{'would fill' if args.dry_run else 'filled'}: {result.filled}")
    print(f"already filled: {result.already}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
