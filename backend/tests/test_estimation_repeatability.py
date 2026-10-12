"""Repeatability gate G2: ARE and the majority list (planning-suite spec 6.3.4)."""

from decimal import Decimal

from app.estimation.engine.repeatability import are, majority_list, single_item_threshold
from app.estimation.engine.schemas import FunctionList
from app.estimation.registry import registry
from estimation_fixtures import appendix_b

REG = registry()


def test_are_formula() -> None:
    assert are(Decimal("100"), Decimal("110")) == Decimal(10) / Decimal(105)
    assert are(Decimal(0), Decimal(0)) == Decimal(0)


def test_single_item_thresholds_match_the_spec() -> None:
    assert single_item_threshold(REG["sfp.weight.ep"], REG).quantize(Decimal("0.1")) == Decimal("40.4")
    assert single_item_threshold(REG["sfp.weight.lf"], REG).quantize(Decimal("0.1")) == Decimal("61.4")


def test_identical_runs_pass_and_say_so() -> None:
    _, fl, _ = appendix_b()
    result = majority_list([fl, fl, fl], REG)
    assert result.passed and result.identical_runs and result.minority == []
    assert result.function_list == fl


def _drop_eps(fl: FunctionList, n: int) -> FunctionList:
    return FunctionList(logical_files=fl.logical_files, elementary_processes=fl.elementary_processes[:-n])


def test_two_of_three_majority_keeps_items_and_reports_minority() -> None:
    _, fl, _ = appendix_b()
    short = _drop_eps(fl, 1)
    result = majority_list([fl, short, short], REG)
    assert len(result.function_list.elementary_processes) == 23
    assert result.minority == [(0, fl.elementary_processes[-1].ep_id)]
    assert result.passed  # 4.6 on ~164 SFP is well inside 10.78%
    assert result.identical_runs is False


def test_large_disagreement_fails_the_gate() -> None:
    _, fl, _ = appendix_b()
    result = majority_list([fl, _drop_eps(fl, 5), fl], REG)
    assert result.max_are > Decimal("0.1078")
    assert result.passed is False
    assert len(result.function_list.elementary_processes) == 24  # majority still adopted


def test_matching_ignores_run_local_lf_ids_but_not_names() -> None:
    _, fl, _ = appendix_b()
    renamed = FunctionList(
        logical_files=[lf.model_copy(update={"lf_id": "X" + lf.lf_id}) for lf in fl.logical_files],
        elementary_processes=[
            ep.model_copy(update={"reads": ["X" + i for i in ep.reads], "maintains": ["X" + i for i in ep.maintains]})
            for ep in fl.elementary_processes
        ],
    )
    result = majority_list([fl, renamed, fl], REG)
    assert result.minority == []
    assert len(result.function_list.items()) == 32
