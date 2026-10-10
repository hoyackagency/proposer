"""Deterministic planning pricing: the two owner anchors and the rounding rules.

Catalog hours are calibrated to reproduce (a) the 16-hour POC floor and (b) a
100-hour sprint for a typical greenfield SaaS plan. If an anchor test fails
after a catalog edit, the owner retuned on purpose -- update the anchor with
them, never silently.
"""

from app.services.pricing.money import money, round_half_up


def test_money_lives_in_one_place() -> None:
    from app.services.pricing import thunderstaff

    assert thunderstaff.money is money
    assert money(78.125) == 78.13
    assert round_half_up(10.725, 2) == 10.73
    assert round_half_up(0.8333333, 3) == 0.833
