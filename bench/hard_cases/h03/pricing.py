"""Graduated pricing. Each tier's limit is the last unit that is billed at that tier's price:
units 1..1000 are free, units 1001..10000 cost 0.02, every further unit costs 0.01."""
from decimal import ROUND_HALF_UP, Decimal

from usage import units_used

TIERS = [(1000, Decimal("0")), (10000, Decimal("0.02")), (None, Decimal("0.01"))]


def price(units):
    total, floor = Decimal("0"), 0
    for limit, unit_price in TIERS:
        if limit is None or units < limit:
            total += (units - floor) * unit_price
            break
        total += (limit - floor - 1) * unit_price
        floor = limit
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def invoice(conn, account_id, year, month):
    return price(units_used(conn, account_id, year, month))
