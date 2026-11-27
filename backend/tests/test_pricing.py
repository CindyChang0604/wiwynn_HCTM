"""Service fee: 5% of subtotal, rounded half-up to whole TWD (F3-07)."""

import pytest

from app.orders.pricing import service_fee, totals


@pytest.mark.parametrize(
    "subtotal,fee",
    [
        (0, 0),
        (1000, 50),
        (1010, 51),  # 50.5 -> 51 (Python's round() would give 50)
        (1030, 52),  # 51.5 -> 52
        (1009, 50),  # 50.45 -> 50
        (1011, 51),  # 50.55 -> 51
        (4800 * 4, 960),
    ],
)
def test_service_fee_rounds_half_up(subtotal, fee):
    assert service_fee(subtotal) == fee


def test_python_round_would_be_wrong_here():
    """Documents why Decimal ROUND_HALF_UP is used (see AI_USAGE.md)."""
    assert round(1010 * 0.05) == 50  # banker's rounding: undercharges
    assert service_fee(1010) == 51


def test_totals():
    assert totals([3200, 1800, 1800]) == (6800, 340, 7140)
