"""Repeatability gate G2: ARE and the majority list (planning-suite spec 6.3.4)."""

from decimal import Decimal

import pytest

from app.estimation.engine.repeatability import are, majority_list, single_item_threshold
from app.estimation.engine.schemas import ElementaryProcess, FunctionList, LogicalFile
from app.estimation.engine.sizing import name_similarity, sfp, validate_function_list
from app.estimation.registry import registry
from estimation_fixtures import QUOTE, appendix_b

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


def _relabel(fl: FunctionList, lf_ids: dict[str, str], ep_ids: dict[str, str] | None = None) -> FunctionList:
    """The same list under other run-local ids: LFs renamed by ``lf_ids``, EPs by ``ep_ids``, references rewritten."""
    ep_ids = ep_ids or {}
    return FunctionList(
        logical_files=[lf.model_copy(update={"lf_id": lf_ids.get(lf.lf_id, lf.lf_id)}) for lf in fl.logical_files],
        elementary_processes=[
            ep.model_copy(
                update={
                    "ep_id": ep_ids.get(ep.ep_id, ep.ep_id),
                    "reads": [lf_ids.get(i, i) for i in ep.reads],
                    "maintains": [lf_ids.get(i, i) for i in ep.maintains],
                }
            )
            for ep in fl.elementary_processes
        ],
    )


def _references_by_name(fl: FunctionList) -> dict[str, tuple[list[str], list[str]]]:
    """EP name -> names of the LFs it reads and maintains; a KeyError means a dangling reference."""
    names = {lf.lf_id: lf.name for lf in fl.logical_files}
    return {ep.name: ([names[i] for i in ep.reads], [names[i] for i in ep.maintains]) for ep in fl.elementary_processes}


def _rename_lf(fl: FunctionList, lf_id: str, name: str) -> FunctionList:
    return FunctionList(
        logical_files=[lf.model_copy(update={"name": name}) if lf.lf_id == lf_id else lf for lf in fl.logical_files],
        elementary_processes=fl.elementary_processes,
    )


def test_a_later_runs_representative_has_its_references_mapped_onto_adopted_lfs() -> None:
    requirements, fl, _ = appendix_b()
    run_0 = _drop_eps(fl, 1)  # misses EP-R-005-4, which reads LF-R-005-1
    run_1 = _relabel(fl, {lf.lf_id: "X" + lf.lf_id for lf in fl.logical_files})
    run_2 = _relabel(fl, {lf.lf_id: "Y" + lf.lf_id for lf in fl.logical_files})
    result = majority_list([run_0, run_1, run_2], REG)
    adopted = result.function_list
    assert result.passed and result.minority == []
    assert len(adopted.elementary_processes) == 24 and len(adopted.logical_files) == 8
    assert _references_by_name(adopted) == _references_by_name(fl)
    issues = validate_function_list(adopted, requirements, REG)
    assert [issue for issue in issues if issue.rule == "unknown_lf"] == []
    assert issues == []
    assert adopted == fl


def test_swapped_lf_ids_do_not_redirect_a_later_runs_references() -> None:
    requirements, fl, _ = appendix_b()
    run_0 = FunctionList(
        logical_files=fl.logical_files,
        elementary_processes=[ep for ep in fl.elementary_processes if ep.ep_id != "EP-R-002-1"],
    )
    swapped = _relabel(fl, {"LF-R-002-1": "LF-R-002-2", "LF-R-002-2": "LF-R-002-1"})
    result = majority_list([run_0, swapped, swapped], REG)
    adopted = result.function_list
    assert result.minority == []
    names = {lf.lf_id: lf.name for lf in adopted.logical_files}
    kept = next(ep for ep in adopted.elementary_processes if ep.ep_id == "EP-R-002-1")
    assert [names[i] for i in kept.maintains] == ["ordering records alpha"]
    assert _references_by_name(adopted) == _references_by_name(fl)
    assert validate_function_list(adopted, requirements, REG) == []


def test_adopted_ids_stay_unique_when_a_later_run_numbers_its_items_differently() -> None:
    requirements, fl, _ = appendix_b()
    extra_lf = LogicalFile(
        lf_id="LF-R-002-0", name="ordering audit trail", kind="ILF", r_ids=["R-002"], quote=QUOTE, provenance="client_stated"
    )
    extra_ep = ElementaryProcess(
        ep_id="EP-R-002-0",
        name="ordering zulu",
        subtype="EI",
        maintains=["LF-R-002-0"],
        r_ids=["R-002"],
        quote=QUOTE,
        provenance="client_stated",
    )
    grown = FunctionList(
        logical_files=[extra_lf, *fl.logical_files], elementary_processes=[extra_ep, *fl.elementary_processes]
    )
    # Runs 1 and 2 found one more LF and EP under R-002 and number from them, so their R-002 ids shift by one
    # and the new items take ids that run 0 uses for other items.
    shifted = _relabel(
        grown,
        {f"LF-R-002-{n}": f"LF-R-002-{n + 1}" for n in range(3)},
        {f"EP-R-002-{n}": f"EP-R-002-{n + 1}" for n in range(7)},
    )
    result = majority_list([fl, shifted, shifted], REG)
    adopted = result.function_list
    assert result.minority == []
    assert adopted.elementary_processes[:24] == fl.elementary_processes  # run 0's items keep their ids
    assert adopted.logical_files[:8] == fl.logical_files
    ids = [item.item_id for item in adopted.items()]
    assert len(ids) == 34 and len(set(ids)) == 34
    assert _references_by_name(adopted) == _references_by_name(grown)
    assert validate_function_list(adopted, requirements, REG) == []


@pytest.mark.parametrize(
    ("name_1", "name_2"),
    [
        ("accounts records alphas", "accounts records alpha x"),  # similarity 0.98 and 0.96 to run 0's name
        ("accounts records a", "Accounts Records Alpha!"),  # exactly 0.9, and a variant equal once normalised
    ],
)
def test_lf_name_variants_at_or_above_the_threshold_keep_every_ep(name_1: str, name_2: str) -> None:
    _, fl, _ = appendix_b()
    for name in (name_1, name_2):
        assert name_similarity("accounts records alpha", name) >= REG["repeat.name_similarity"]
    runs = [fl, _rename_lf(fl, "LF-R-001-1", name_1), _rename_lf(fl, "LF-R-001-1", name_2)]
    result = majority_list(runs, REG)
    assert result.max_are == 0 and result.passed
    assert result.minority == []
    assert result.function_list == fl
    assert sfp(result.function_list, REG) == sfp(fl, REG)


def test_eps_on_an_lf_that_does_not_match_do_not_match() -> None:
    _, fl, _ = appendix_b()
    assert name_similarity("accounts records alpha", "accounts ledger") < REG["repeat.name_similarity"]
    result = majority_list([fl, _rename_lf(fl, "LF-R-001-1", "accounts ledger"), fl], REG)
    assert result.minority == [(1, f"EP-R-001-{j}") for j in range(1, 5)] + [(1, "LF-R-001-1")]
    assert result.function_list == fl
