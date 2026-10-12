"""SFP sizing and the IFPUG validation rules (planning-suite spec 6.3.1-6.3.2, 6.3.5)."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.estimation.engine.schemas import ElementaryProcess, FunctionList, LogicalFile, Requirement
from app.estimation.engine.sizing import (
    base_function_list,
    hlfpa_check,
    name_similarity,
    sfp,
    validate_function_list,
)
from app.estimation.registry import registry
from estimation_fixtures import QUOTE, appendix_b

REG = registry()


def _lf(lf_id: str, kind: str = "ILF", r_id: str = "R-001") -> LogicalFile:
    return LogicalFile(lf_id=lf_id, name=lf_id, kind=kind, r_ids=[r_id], quote=QUOTE, provenance="client_stated")


def _ep(ep_id: str, subtype: str, reads=(), maintains=(), r_id: str = "R-001", **kw) -> ElementaryProcess:
    """A true IFPUG boolean always carries its quote (6.3.1), so the helper supplies one."""
    flag_quotes = {flag: QUOTE for flag in ("is_control_input", "derives_data", "alters_behaviour") if kw.get(flag)}
    return ElementaryProcess(ep_id=ep_id, name=kw.pop("name", ep_id), subtype=subtype, reads=list(reads),
                             maintains=list(maintains), r_ids=[r_id], quote=QUOTE, provenance="client_stated",
                             flag_quotes=flag_quotes, **kw)


REQS = [Requirement(r_id="R-001", provenance="client_stated")]


def test_appendix_b_size_is_166_4_sfp() -> None:
    requirements, fl, _ = appendix_b()
    assert len(fl.elementary_processes) == 24 and len(fl.logical_files) == 8
    assert sfp(fl, REG) == Decimal("166.4")
    assert validate_function_list(fl, requirements, REG) == []
    assert validate_function_list(fl, requirements, REG, snapshot=QUOTE) == []


def test_schema_rejects_unknown_enums_missing_quote_and_missing_rid() -> None:
    with pytest.raises(ValidationError):
        LogicalFile(lf_id="L", name="n", kind="TABLE", r_ids=["R-001"], quote=QUOTE, provenance="client_stated")
    with pytest.raises(ValidationError):
        LogicalFile(lf_id="L", name="n", kind="ILF", r_ids=["R-001"], quote="", provenance="client_stated")
    with pytest.raises(ValidationError):
        ElementaryProcess(ep_id="E", name="n", subtype="EI", r_ids=[], quote=QUOTE, provenance="client_stated")
    with pytest.raises(ValidationError):
        Requirement(r_id="REQ-1", provenance="client_stated")
    with pytest.raises(ValidationError, match="derives_data"):
        ElementaryProcess(ep_id="E", name="n", subtype="EO", derives_data=True, r_ids=["R-001"], quote=QUOTE, provenance="client_stated")
    with pytest.raises(ValidationError):
        ElementaryProcess(ep_id="E", name="n", subtype="EO", flag_quotes={"is_hidden": QUOTE}, r_ids=["R-001"], quote=QUOTE, provenance="client_stated")


@pytest.mark.parametrize("blank", [" ", "\n\t ", "\u00a0\u2003"])
def test_whitespace_only_quotes_are_rejected(blank: str) -> None:
    """6.2, 6.3.1: a blank quote would match every snapshot, so the schema refuses it."""
    with pytest.raises(ValidationError, match="quote"):
        LogicalFile(lf_id="L", name="n", kind="ILF", r_ids=["R-001"], quote=blank, provenance="client_stated")
    with pytest.raises(ValidationError, match="quote"):
        ElementaryProcess(ep_id="E", name="n", subtype="EQ", r_ids=["R-001"], quote=blank, provenance="client_stated")
    with pytest.raises(ValidationError, match="flag_quotes"):
        ElementaryProcess(ep_id="E", name="n", subtype="EO", derives_data=True, flag_quotes={"derives_data": blank},
                          r_ids=["R-001"], quote=QUOTE, provenance="client_stated")
    with pytest.raises(ValidationError, match="flag_quotes"):
        ElementaryProcess(ep_id="E", name="n", subtype="EQ", flag_quotes={"alters_behaviour": blank},
                          r_ids=["R-001"], quote=QUOTE, provenance="client_stated")


def test_blank_quote_that_bypassed_the_schema_is_not_found_in_the_snapshot() -> None:
    """An empty normalised quote is a substring of every snapshot; the check treats it as not found."""
    lf = _lf("L1").model_copy(update={"quote": " \n "})
    ep = _ep("W", "EI", maintains=["L1"]).model_copy(update={"quote": "\t"})
    flagged = _ep("C", "EI", maintains=["L1"]).model_copy(update={"flag_quotes": {"alters_behaviour": "  "}})
    issues = validate_function_list(FunctionList(logical_files=[lf], elementary_processes=[ep, flagged]), REQS, REG,
                                    snapshot="The client said so.")
    assert sorted(i.item_id for i in issues if i.rule == "quote_not_in_snapshot") == ["C", "L1", "W"]


def _rules(fl: FunctionList, reqs=REQS, snapshot=None) -> set[str]:
    return {i.rule for i in validate_function_list(fl, reqs, REG, snapshot) if i.blocking}


def test_ei_must_maintain_an_ilf_unless_control_input() -> None:
    assert "ei_maintains_ilf" in _rules(FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("E1", "EI", reads=["L1"]), _ep("E2", "EI", maintains=["L1"])]))
    assert _rules(FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("E1", "EI", is_control_input=True), _ep("E2", "EI", maintains=["L1"])])) == set()


def test_eq_shape_rules() -> None:
    base = [_lf("L1")]
    writer = _ep("W", "EI", maintains=["L1"])
    for bad in (_ep("Q", "EQ"), _ep("Q", "EQ", reads=["L1"], maintains=["L1"]), _ep("Q", "EQ", reads=["L1"], derives_data=True), _ep("Q", "EQ", reads=["L1"], alters_behaviour=True)):
        assert "eq_shape" in _rules(FunctionList(logical_files=base, elementary_processes=[writer, bad]))


def test_retrieval_only_eo_is_rejected() -> None:
    """6.3.2: an output that derives no data, alters no behaviour and maintains no ILF is an EQ, not an EO."""
    writer = _ep("W", "EI", maintains=["L1"])
    retrieval = _ep("O", "EO", reads=["L1"])
    issues = validate_function_list(FunctionList(logical_files=[_lf("L1")], elementary_processes=[writer, retrieval]), REQS, REG)
    assert [(i.rule, i.item_id, i.blocking) for i in issues] == [("eo_shape", "O", True)]


def test_eo_with_derives_data_passes() -> None:
    writer = _ep("W", "EI", maintains=["L1"])
    for eo in (_ep("O", "EO", reads=["L1"], derives_data=True), _ep("O", "EO", reads=["L1"], alters_behaviour=True),
               _ep("O", "EO", reads=["L1"], maintains=["L1"])):
        assert validate_function_list(FunctionList(logical_files=[_lf("L1")], elementary_processes=[writer, eo]), REQS, REG) == []


def test_ilf_must_be_maintained_and_eif_only_read() -> None:
    assert "ilf_maintained" in _rules(FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("Q", "EQ", reads=["L1"])]))
    eif = _lf("X", kind="EIF")
    assert "eif_read_only" in _rules(FunctionList(logical_files=[_lf("L1"), eif], elementary_processes=[_ep("W", "EI", maintains=["L1", "X"])]))
    assert "eif_read_only" in _rules(FunctionList(logical_files=[_lf("L1"), eif], elementary_processes=[_ep("W", "EI", maintains=["L1"])]))


def test_primary_rid_must_exist_and_not_be_withdrawn() -> None:
    fl = FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("W", "EI", maintains=["L1"])])
    assert "primary_rid" in _rules(fl, reqs=[Requirement(r_id="R-001", provenance="client_stated", withdrawn=True)])
    assert "primary_rid" in _rules(fl, reqs=[Requirement(r_id="R-009", provenance="client_stated")])


def test_unknown_lf_duplicate_ids_and_quotes_outside_snapshot() -> None:
    fl = FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("W", "EI", maintains=["L1", "L9"]), _ep("W", "EI", maintains=["L1"])])
    assert {"unknown_lf", "duplicate_id"} <= _rules(fl)
    ok = FunctionList(logical_files=[_lf("L1")], elementary_processes=[_ep("W", "EI", maintains=["L1"])])
    assert "quote_not_in_snapshot" in _rules(ok, snapshot="nothing relevant here")
    assert _rules(ok, snapshot="[SRC-1]\nThe   client\nsaid so.") == set()
    flagged = FunctionList(logical_files=[_lf("L1")], elementary_processes=[
        _ep("W", "EI", maintains=["L1"]),
        ElementaryProcess(ep_id="C", name="set alarm", subtype="EI", is_control_input=True, flag_quotes={"is_control_input": "sets the alarm level"},
                          r_ids=["R-001"], quote=QUOTE, provenance="client_stated"),
    ])
    assert "quote_not_in_snapshot" in _rules(flagged, snapshot="The client said so.")
    assert _rules(flagged, snapshot="The client said so. It sets the alarm level.") == set()


def test_near_duplicate_names_are_flagged_but_not_blocking() -> None:
    fl = FunctionList(logical_files=[_lf("L1")], elementary_processes=[
        _ep("E1", "EI", maintains=["L1"], name="Create customer order"),
        _ep("E2", "EI", maintains=["L1"], name="Create customer orders"),
    ])
    issues = validate_function_list(fl, REQS, REG)
    assert [(i.rule, i.blocking) for i in issues] == [("possible_duplicate", False)]
    assert name_similarity("Create customer order", "create  CUSTOMER order!") == Decimal(1)


# difflib's ratio is 19/20 one way and 3/4 the other on this pair; the longest common subsequence is 19 of 20
# characters ("view view item sync"), so the better direction, 2 x 19 / 40, is the symmetric value.
ORDER_SENSITIVE = ("view views item sync", "views view item sync")


def test_name_similarity_is_symmetric() -> None:
    a, b = ORDER_SENSITIVE
    assert name_similarity(a, b) == name_similarity(b, a) == Decimal("0.95")
    assert name_similarity("tier 1 pricing", "tier 2 pricing") == name_similarity("tier 2 pricing", "tier 1 pricing")


@pytest.mark.parametrize("names", [ORDER_SENSITIVE, ORDER_SENSITIVE[::-1]])
def test_near_duplicates_are_flagged_whichever_is_listed_first(names: tuple[str, str]) -> None:
    fl = FunctionList(logical_files=[_lf("L1")], elementary_processes=[
        _ep("E1", "EI", maintains=["L1"], name=names[0]),
        _ep("E2", "EI", maintains=["L1"], name=names[1]),
    ])
    issues = validate_function_list(fl, REQS, REG)
    assert [(i.rule, i.item_id, i.blocking) for i in issues] == [("possible_duplicate", "E2", False)]


def test_optional_and_withdrawn_requirements_leave_the_base() -> None:
    reqs = [Requirement(r_id="R-001", provenance="client_stated"), Requirement(r_id="R-002", provenance="optional")]
    fl = FunctionList(logical_files=[_lf("L1"), _lf("L2", r_id="R-002")], elementary_processes=[_ep("W", "EI", maintains=["L1"])])
    base = base_function_list(fl, reqs)
    assert [lf.lf_id for lf in base.logical_files] == ["L1"]
    assert sfp(base, REG) == Decimal("11.6")


def test_hlfpa_check_matches_appendix_b() -> None:
    _, fl, _ = appendix_b()
    check = hlfpa_check(fl, Decimal("166.4"), REG, "new_development")
    assert check.hlfpa == Decimal("154")
    assert check.corrected == Decimal("166.32")
    assert check.ratio.quantize(Decimal("0.001")) == Decimal("1.000")
    assert check.flagged is False
    assert hlfpa_check(fl, Decimal("166.4"), REG, "enhancement") is None


def test_hlfpa_flags_unusual_mix_only_at_100_sfp_and_above() -> None:
    _, fl, _ = appendix_b()
    assert hlfpa_check(fl, Decimal("250"), REG, "new_development").flagged is True
    small = FunctionList(logical_files=fl.logical_files[:1], elementary_processes=fl.elementary_processes[:2])
    assert hlfpa_check(small, Decimal("99"), REG, "new_development").flagged is False
