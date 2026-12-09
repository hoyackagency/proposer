from decimal import Decimal as D

import pytest

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.allowance import overage_charge, overage_hours


def test_overage_hours_is_the_excess_and_never_negative():
    assert overage_hours(D("45"), D("40")) == D("5")
    assert overage_hours(D("30"), D("40")) == D("0")
    assert overage_hours(D("40"), D("40")) == D("0")


@pytest.mark.parametrize("used,included", [("-1", "40"), ("5", "-1")])
def test_negative_input_is_refused(used, included):
    with pytest.raises(RuleError) as error:
        overage_hours(D(used), D(included))
    assert error.value.code == "negative_amount"


def test_overage_charge_is_unrounded_and_negative_rate_refused():
    assert overage_charge(D("45.5"), D("40"), D("120.125")) == D("660.6875")
    assert overage_charge(D("30"), D("40"), D("120")) == D("0")
    with pytest.raises(RuleError):
        overage_charge(D("45"), D("40"), D("-1"))
