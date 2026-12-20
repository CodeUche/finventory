"""Step 6 (revised 2026-12-19): customer, product and expense create are NOT on the phone.

The founder said everything except new sale and record payment is read only for now. The old create
tests were replaced by checks that those three creates are closed and that reads still work."""

import json
import logging

from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.customers.models import Customer
from apps.expenses.models import Expense
from apps.inventory.models import Product

from .build_helpers import PHONE_ON, make_org, make_user, phone_for

CUSTOMERS = "/api/v1/customers/"
PRODUCTS = "/api/v1/inventory/products/"
EXPENSES = "/api/v1/expenses/"


def code(res):
    b = json.loads(res.content or b"null")
    return b["error"]["code"] if isinstance(b, dict) and "error" in b else None


@override_settings(**PHONE_ON)
class CreatesAreClosedTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.client_, self.data = phone_for(self.owner, self.org, "full")

    def test_customer_product_and_expense_create_are_closed_even_at_full(self):
        for url, payload in ((CUSTOMERS, {"name": "A"}),
                             (PRODUCTS, {"sku": "S", "name": "P", "selling_price": "1.00", "unit_of_measure": "unit"}),
                             (EXPENSES, {"amount": "10.00", "description": "x", "expense_date": "2026-12-01",
                                         "payment_method": "cash"})):
            r = self.client_.post(url, payload, format="json", HTTP_IDEMPOTENCY_KEY="k")
            self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"), url)
        self.assertFalse(Customer.objects.filter(organisation=self.org).exists())
        self.assertFalse(Product.objects.filter(organisation=self.org).exists())
        self.assertFalse(Expense.objects.filter(organisation=self.org).exists())

    @override_settings(MOBILE_ALLOW_EXPENSE_CREATE=True)
    def test_the_old_expense_switch_opens_nothing(self):
        r = self.client_.post(EXPENSES, {"amount": "10.00", "description": "x", "expense_date": "2026-12-01",
                                         "payment_method": "cash"}, format="json", HTTP_IDEMPOTENCY_KEY="k")
        self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"))

    def test_reads_still_work(self):
        for url in (CUSTOMERS, PRODUCTS, EXPENSES):
            self.assertEqual(self.client_.get(url).status_code, 200, url)

    def test_passes_never_reach_the_logs(self):
        access = self.data["tokens"]["access"]
        refresh = self.data["tokens"]["refresh"]
        seen = []

        class Catch(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage() + " " + str(record.__dict__.get("args", "")))

        handler = Catch(level=logging.DEBUG)
        names = [n for n in logging.root.manager.loggerDict if n.startswith(("apps", "django"))] + [""]
        loggers = [logging.getLogger(n) for n in names]
        saved = [lg.level for lg in loggers]
        for lg in loggers:
            lg.addHandler(handler)
            lg.setLevel(logging.DEBUG)
        try:
            self.client_.post(CUSTOMERS, {"name": "x"}, format="json")
            self.client_.get(CUSTOMERS + "?org=bad")
            self.client_.get("/api/v1/sales/invoices/9/delete/")
        finally:
            for lg, lvl in zip(loggers, saved):
                lg.removeHandler(handler)
                lg.setLevel(lvl)
        self.assertTrue(seen, "expected some log lines from the refused requests")
        joined = "\n".join(seen)
        self.assertNotIn(access, joined)
        self.assertNotIn(refresh, joined)
