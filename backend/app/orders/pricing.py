"""Order pricing (F3-07).

Service fee = 5% of the ticket subtotal, rounded half-up to whole TWD.
Python's round() rounds half to EVEN (round(50.5) == 50), which would
undercharge on exact halves, so Decimal with ROUND_HALF_UP is used.
"""

from decimal import ROUND_HALF_UP, Decimal

from app.core.config import get_settings


def service_fee(subtotal: int) -> int:
    rate = Decimal(get_settings().service_fee_rate)
    return int((Decimal(subtotal) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def totals(unit_prices: list[int]) -> tuple[int, int, int]:
    """Return (subtotal, service_fee, total)."""
    subtotal = sum(unit_prices)
    fee = service_fee(subtotal)
    return subtotal, fee, subtotal + fee
