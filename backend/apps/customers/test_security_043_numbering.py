"""F14: store-credit receipt numbers go up by number, not by text order (SC-9999 then SC-10000)."""
from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.accounting.tests import _make_org, _make_user
from apps.customers import store_credit as sc
from apps.customers.models import Customer, StoreCreditMovement


class ReceiptNumberTests(TestCase):
    def setUp(self):
        self.user = _make_user("sc043@example.com")
        self.org = _make_org(self.user, "SC Org")
        self.cust = Customer.objects.create(organisation=self.org, name="Ada", code="C-1")

    def add(self, number):
        StoreCreditMovement.objects.create(
            organisation=self.org, customer=self.cust, kind="topup", amount=Decimal("1"),
            balance_after=Decimal("1"), entry_date=date(2026, 3, 1), receipt_number=number)

    def test_the_first_number_is_1(self):
        self.assertEqual(sc._next_receipt_number(self.org), "SC-0001")

    def test_after_9999_comes_10000_and_then_10001(self):
        self.add("SC-9999")
        self.assertEqual(sc._next_receipt_number(self.org), "SC-10000")
        self.add("SC-10000")
        self.assertEqual(sc._next_receipt_number(self.org), "SC-10001")

    def test_odd_numbers_are_ignored_and_the_highest_wins(self):
        for n in ("SC-0003", "SC-0120", "SC-ABC", "SC-0007"):
            self.add(n)
        self.assertEqual(sc._next_receipt_number(self.org), "SC-0121")
