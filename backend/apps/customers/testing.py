"""Test helpers for store credit (never used by application code).

The balance is the sum of the customer's StoreCreditMovement rows, so a test cannot just type
``customer.store_credit = 300``: it needs a movement. ``give_store_credit`` writes one opening-style
movement WITHOUT a ledger entry, which is what the older sale tests need (they assert on the sale's
own journal). Tests that care about the books use ``store_credit.topup`` instead.
"""

from decimal import Decimal

from . import store_credit as sc
from .models import StoreCreditMovement


def give_store_credit(customer, amount):
    movement = sc._move(
        customer.organisation, customer.pk, StoreCreditMovement.Kind.OPENING, Decimal(str(amount)),
        source_ref="test", note="test credit",
    )
    customer.refresh_from_db()
    return movement
