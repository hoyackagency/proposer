"""The Proposer intake hold set by spine before it restarts the shared Hermes hops (plan 10-20).

Spine's A2A fleet and its release's cluster apply restart LiteLLM, the runtime gateway and the edge. Before they do, they
set a hold in ``northstar_runtime.proposer_intake_hold`` and wait (at most 600 s) for open Proposer model calls to
finish. While it is held this process claims no background write and starts no review (write_jobs, the review worker),
and a queued write reads held ``HELD``. Each hold expires by itself, so a crashed holder cannot freeze intake.

The read is ``northstar_runtime.proposer_intake_held()`` (spine ``scripts/proposer_runtime.sql``, granted to
``proposer_app``). It runs in a savepoint, so where the function does not exist (no ``northstar_runtime`` schema: a local
database, SQLite tests) it reads false and the caller's transaction carries on.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

LOG = logging.getLogger(__name__)
HELD = "gateway restart pending"  # the held field of a queued write while the hold is set
HELD_SQL = text("SELECT northstar_runtime.proposer_intake_held()")


def held(connection) -> bool:
    """True while spine holds Proposer intake. ``connection`` is a Session or a Connection; any failure reads false."""
    try:
        with connection.begin_nested():
            value = connection.execute(HELD_SQL).scalar()
    except Exception:  # the function is missing, or the database is unreachable: never block on the hold itself
        return False
    return value is True or value == 1


def held_engine(engine) -> bool:
    """held() on a short connection of its own (the write claim and the review loop)."""
    try:
        with engine.connect() as connection:
            return held(connection)
    except Exception:
        return False


def held_reason(session) -> str | None:
    return HELD if held(session) else None


class HoldLog:
    """Logs a worker's gateway-restart hold on state change only, like model_rotation.HoldLog for a rotation."""

    def __init__(self, logger, worker: str) -> None:
        self.logger, self.worker, self.holding = logger, worker, False

    def update(self, pending: bool) -> bool:
        if pending and not self.holding:
            self.logger.warning("%s holding new work: a gateway restart is pending", self.worker)
        elif self.holding and not pending:
            self.logger.info("%s gateway restart hold ended; new work starts again", self.worker)
        self.holding = pending
        return pending
