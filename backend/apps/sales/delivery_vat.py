"""
VAT on a delivery charge, in one place.

A delivery fee charged with goods is part of that supply and follows the goods
(Nigeria Tax Act 2025; tax adviser ruling): 7.5% on taxable lines, 0% on
zero-rated lines, none on exempt lines, and a basket of mixed lines splits the
charge between its lines in proportion to their value, each share taking its
own line's rate.

THE rule, and the only one: every screen and every server path gets the same
figures from it. The web / desktop code (frontend/src/lib/saleMath.ts) ports
these exact steps and a shared fixture proves the two agree to the kobo
(backend/apps/sales/fixtures/delivery_vat_vectors.json, written by
test_delivery_vat_parity.py and read by frontend/src/test/saleMathParity.test.ts):

  1. share_i  = round2(shipping x value_i / sum(values)), the LAST line takes
                shipping minus the shares before it, so the shares add up to
                the charge exactly.
  2. vat_i    = round2(share_i x rate_i / 100), rounded line by line.
  3. delivery VAT = sum(vat_i).

A delivery billed on its own, with no goods (a courier job), is not a "delivery
charge" at all: it is an ordinary service line, standard-rated through the
service's own tax class like any other service.
"""
from decimal import Decimal

from apps.core.utils import round_money

ZERO = Decimal("0")


def split_delivery(shipping, basis):
    """[(share, vat)] per line, in the order of `basis`.

    basis is [(line value after discount and adjustment, line VAT rate in percent)].
    Returns zeros for a zero charge or no value to spread it over; the caller decides
    whether the rule is on at all (rules.delivery_vat_follows_goods).
    """
    shipping = round_money(Decimal(str(shipping or 0)))
    out = [(ZERO, ZERO) for _ in basis]
    if shipping <= 0 or not basis:
        return out
    values = [Decimal(str(v)) for v, _ in basis]
    base = sum(values, ZERO)
    if base <= 0:
        return out
    result, running = [], ZERO
    last = len(basis) - 1
    for i, ((_, rate), value) in enumerate(zip(basis, values)):
        share = shipping - running if i == last else round_money(shipping * value / base)
        running += share
        vat = round_money(share * Decimal(str(rate or 0)) / Decimal("100"))
        result.append((share, vat))
    return result


def delivery_vat(shipping, basis):
    """Total VAT on the delivery charge for this basket."""
    return sum((vat for _, vat in split_delivery(shipping, basis)), ZERO)
