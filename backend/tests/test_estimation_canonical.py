from decimal import Decimal
from pathlib import Path

import pytest

from app.estimation.canonical import canonical_json, sha256_of
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input

FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "synthetic_outputs.json"


def test_key_order_and_whitespace_do_not_change_the_hash():
    assert sha256_of({"b": 1, "a": [Decimal("1.50")]}) == sha256_of({"a": [Decimal("1.50")], "b": 1})
    assert canonical_json({"a": Decimal("1.50")}) == '{"a":"1.50"}'


def test_bool_stays_json_bool():
    assert canonical_json({"t": True, "f": False, "n": None}) == '{"f":false,"n":null,"t":true}'


def test_float_is_rejected():
    with pytest.raises(TypeError):
        canonical_json({"x": 0.1})


def test_nonfinite_decimal_is_rejected():
    for bad in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(TypeError):
            canonical_json({"x": Decimal(bad)})


def test_non_str_key_is_rejected():
    with pytest.raises(TypeError):
        canonical_json({1: "a"})


def test_legacy_outputs_unchanged():
    assert canonical_json(run_engines(synthetic_input()).outputs) == FIXTURE.read_text(encoding="utf-8")
