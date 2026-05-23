from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, func, insert, select, text
from sqlmodel import SQLModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: F401


TABLE_ORDER = [
    "agentconfig",
    "campaign",
    "client",
    "proposal",
    "agentrun",
    "crossexamination",
    "generateddocument",
    "painchainanalysis",
    "pricingmodel",
    "qarecord",
    "transcript",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="One-time migration from local SQLite proposer.db to container Postgres.")
    parser.add_argument(
        "--sqlite-path",
        default="proposer.db",
        help="Path to the source SQLite DB. In Docker, mount it read-only and pass /tmp/proposer.db.",
    )
    parser.add_argument(
        "--postgres-url",
        default=os.getenv("DATABASE_URL"),
        help="Target SQLAlchemy Postgres URL. Defaults to DATABASE_URL from the container environment.",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help="Delete existing target rows before copying. Without this flag, the script refuses to run if target data exists.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    sqlite_path = Path(args.sqlite_path)
    if not sqlite_path.exists():
        raise SystemExit(f"SQLite source does not exist: {sqlite_path}")
    if not args.postgres_url:
        raise SystemExit("Postgres URL is required. Set DATABASE_URL or pass --postgres-url.")
    if not args.postgres_url.startswith("postgresql"):
        raise SystemExit("Target URL must be a PostgreSQL SQLAlchemy URL.")

    source = create_engine(f"sqlite:///{sqlite_path.resolve()}")
    target = create_engine(args.postgres_url)
    SQLModel.metadata.create_all(target)

    tables = [SQLModel.metadata.tables[name] for name in TABLE_ORDER if name in SQLModel.metadata.tables]
    with target.begin() as connection:
        existing_counts = {table.name: connection.scalar(select(func.count()).select_from(table)) or 0 for table in tables}
        non_empty = {name: count for name, count in existing_counts.items() if count}
        if non_empty and not args.truncate:
            formatted = ", ".join(f"{name}={count}" for name, count in non_empty.items())
            raise SystemExit(f"Target database is not empty ({formatted}). Re-run with --truncate to replace it.")
        if args.truncate:
            for table in reversed(tables):
                connection.execute(table.delete())

    copied: dict[str, int] = {}
    with source.connect() as source_connection, target.begin() as target_connection:
        source_table_names = set(source_connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars())
        for table in tables:
            if table.name not in source_table_names:
                copied[table.name] = 0
                continue
            source_columns = [row[1] for row in source_connection.execute(text(f"PRAGMA table_info({table.name})")).all()]
            target_columns = [column.name for column in table.columns]
            copy_columns = [column for column in target_columns if column in source_columns]
            rows = [dict(row._mapping) for row in source_connection.execute(select(*[table.c[column] for column in copy_columns]))]
            if rows:
                target_connection.execute(insert(table), rows)
            copied[table.name] = len(rows)

    print("Migration complete.")
    for table_name in TABLE_ORDER:
        if table_name in copied:
            print(f"{table_name}: {copied[table_name]}")


if __name__ == "__main__":
    main()
