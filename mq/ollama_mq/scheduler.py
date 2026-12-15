"""The scheduling decision, as a pure function of the waiting requests, the loaded models and the clock.

Nothing here does I/O or reads the time: `pick` takes `now`, so tests drive it with an injected clock.

Rules, in order (docs/mq-plan.md "Scheduling"):

1. Effective class. A request's class rank (0 is most urgent) improves by one for every `aging_seconds` it has
   waited, down to 0, so batch work cannot starve.
2. Batch cap. Once `max_run_same_model` dispatches in a row went to one model, and a request in the best effective
   class for another model has waited at least `affinity_hold_seconds`, the oldest such request goes next.
3. Model affinity. Otherwise, among the requests in the best effective class, the oldest one for a model already
   loaded goes first; if none is for a loaded model, the oldest in the class goes (one deliberate swap).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence


@dataclass(frozen=True)
class Policy:
    aging_seconds: float = 300.0
    max_run_same_model: int = 8
    affinity_hold_seconds: float = 120.0


@dataclass
class Waiting:
    """One queued request as the scheduler sees it. `seq` breaks ties between equal enqueue times (FIFO)."""

    seq: int
    profile: str
    klass: str
    rank: int
    model: str
    enqueued_at: float
    payload: object = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class RunState:
    """The model of the last dispatches: `model` got the last `count` dispatches in a row."""

    model: str | None = None
    count: int = 0

    def after(self, model: str) -> "RunState":
        return RunState(model, self.count + 1 if model == self.model else 1)


def effective_rank(item: Waiting, now: float, policy: Policy) -> int:
    if policy.aging_seconds <= 0:
        return item.rank
    steps = int(max(0.0, now - item.enqueued_at) // policy.aging_seconds)
    return max(0, item.rank - steps)


def _oldest(items: Iterable[Waiting]) -> Waiting | None:
    return min(items, key=lambda item: (item.enqueued_at, item.seq), default=None)


def pick(queue: Sequence[Waiting], loaded: Iterable[str], now: float, run: RunState = RunState(),
         policy: Policy = Policy()) -> Waiting | None:
    """The request to dispatch next, or None for an empty queue."""
    if not queue:
        return None
    ranks = {item.seq: effective_rank(item, now, policy) for item in queue}
    best = min(ranks.values())
    candidates = [item for item in queue if ranks[item.seq] == best]

    if run.model is not None and run.count >= policy.max_run_same_model:
        held = [item for item in candidates
                if item.model != run.model and now - item.enqueued_at >= policy.affinity_hold_seconds]
        if held:
            return _oldest(held)

    loaded = set(loaded)
    return _oldest(item for item in candidates if item.model in loaded) or _oldest(candidates)
