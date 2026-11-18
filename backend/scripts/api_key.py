"""Make, list and revoke Proposer's machine keys (NRST-26). Run in backend/ with the app's DATABASE_URL:

    python -m scripts.api_key create --organization <organization id> --name updraft [--role member|viewer] [--days N]
    python -m scripts.api_key list
    python -m scripts.api_key revoke <key id>

`create` prints the key once; it is kept only as a hash. The caller sends it as `Authorization: Bearer <key>`.
"""

import argparse
import sys
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlmodel import Session, select

from app.core import db
from app.models.api_credential import API_CREDENTIAL_ROLES, ApiCredential
from app.services import api_credentials


def _state(credential: ApiCredential, now: datetime) -> str:
    if credential.revoked_at is not None:
        return "revoked"
    if credential.expires_at is not None and credential.expires_at <= now:
        return "expired"
    return "active"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.api_key", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="make a key and print it once")
    create.add_argument("--organization", type=UUID, required=True, help="the core.organizations id the key acts for")
    create.add_argument("--name", required=True, help="what uses the key, for the list")
    create.add_argument("--role", choices=API_CREDENTIAL_ROLES, default="member")
    create.add_argument("--days", type=int, help="the key stops working after this many days (default: never)")
    commands.add_parser("list", help="every key, newest first")
    revoke = commands.add_parser("revoke", help="stop a key working")
    revoke.add_argument("id", type=UUID)
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    with Session(db.engine) as session:
        if args.command == "create":
            expires_at = now + timedelta(days=args.days) if args.days else None
            try:
                credential, key = api_credentials.create(session, args.organization, args.name, args.role, expires_at)
            except ValueError as error:
                print(error, file=sys.stderr)
                return 2
            session.commit()
            print(f"id            {credential.id}")
            print(f"organization  {credential.organization_id}")
            print(f"role          {credential.role}")
            print(f"key           {key}")
            print("The key is shown this once. Send it as: Authorization: Bearer <key>", file=sys.stderr)
            return 0
        if args.command == "list":
            rows = session.exec(select(ApiCredential).order_by(ApiCredential.created_at.desc())).all()  # type: ignore[attr-defined]
            for row in rows:
                used = row.last_used_at.isoformat(timespec="seconds") if row.last_used_at else "never"
                print(f"{row.id}  {_state(row, now):8}  {row.role:6}  org={row.organization_id}  "
                      f"{row.key_prefix}...  last_used={used}  {row.name}")
            return 0
        credential = api_credentials.revoke(session, args.id)
        if credential is None:
            print(f"No key with id {args.id}", file=sys.stderr)
            return 1
        session.commit()
        print(f"{credential.id} revoked at {credential.revoked_at.isoformat(timespec='seconds')}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
