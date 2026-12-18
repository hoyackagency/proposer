"""The pure scheduling decision, with an injected clock."""

from ollama_mq.scheduler import Policy, RunState, Waiting, effective_rank, pick

INTERACTIVE, PIPELINE, NORMAL, BATCH = 0, 1, 2, 3
P = Policy(aging_seconds=300, max_run_same_model=8, affinity_hold_seconds=120)


def w(seq, rank, model, at, profile="p"):
    return Waiting(seq, profile, str(rank), rank, model, at)


def test_empty_queue_picks_nothing():
    assert pick([], [], 0.0) is None


def test_the_most_urgent_class_goes_first_whatever_the_model():
    queue = [w(1, BATCH, "a", 0), w(2, PIPELINE, "b", 5), w(3, INTERACTIVE, "c", 9)]
    assert pick(queue, ["a"], 10, policy=P).seq == 3


def test_fifo_within_a_class_when_no_model_is_loaded():
    queue = [w(2, BATCH, "a", 5), w(1, BATCH, "b", 0), w(3, BATCH, "c", 5)]
    assert pick(queue, [], 10, policy=P).seq == 1


def test_equal_enqueue_times_fall_back_to_arrival_order():
    queue = [w(2, BATCH, "a", 0), w(1, BATCH, "a", 0)]
    assert pick(queue, [], 0, policy=P).seq == 1


def test_a_loaded_model_goes_first_within_the_class():
    queue = [w(1, BATCH, "cold", 0), w(2, BATCH, "warm", 50)]
    assert pick(queue, ["warm"], 60, policy=P).seq == 2


def test_affinity_never_crosses_classes():
    queue = [w(1, PIPELINE, "cold", 50), w(2, BATCH, "warm", 0)]
    assert pick(queue, ["warm"], 60, policy=P).seq == 1


def test_aging_lifts_one_class_per_period_and_stops_at_the_top():
    item = w(1, BATCH, "a", 0)
    assert [effective_rank(item, t, P) for t in (0, 299, 300, 600, 900, 5000)] == [3, 3, 2, 1, 0, 0]


def test_an_aged_batch_request_outranks_a_fresh_pipeline_one():
    queue = [w(1, BATCH, "a", 0), w(2, PIPELINE, "b", 599)]
    assert pick(queue, [], 600, policy=P).seq == 1  # batch aged to rank 1; same class, so the older goes
    assert pick(queue, ["b"], 600, policy=P).seq == 2  # ... unless the other holds a loaded model


def test_one_unloaded_request_behind_many_loaded_ones_waits_for_its_class_to_drain():
    queue = [w(1, BATCH, "cold", 0)] + [w(i, BATCH, "warm", i) for i in range(2, 10)]
    picked = pick(queue, ["warm"], 20, policy=P)
    assert picked.model == "warm" and picked.seq == 2


def test_the_batch_cap_lets_a_held_request_for_another_model_through():
    queue = [w(1, BATCH, "warm", 10), w(2, BATCH, "other", 0)]
    run = RunState("warm", 8)
    assert pick(queue, ["warm"], 119, run, P).seq == 1   # the other model has not waited long enough
    assert pick(queue, ["warm"], 120, run, P).seq == 2   # held long enough: the run is broken
    assert pick(queue, ["warm"], 120, RunState("warm", 7), P).seq == 1  # under the cap: affinity holds


def test_the_batch_cap_only_considers_the_best_class():
    queue = [w(1, PIPELINE, "warm", 100), w(2, BATCH, "other", 0)]
    assert pick(queue, ["warm"], 200, RunState("warm", 50), P).seq == 1


def test_run_state_counts_consecutive_dispatches():
    run = RunState().after("a").after("a").after("b")
    assert run == RunState("b", 1)
    assert RunState().after("a").after("a") == RunState("a", 2)
