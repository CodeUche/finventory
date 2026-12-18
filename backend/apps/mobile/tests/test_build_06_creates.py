"""Step 6: creates from the phone (customer, product, expense behind its switch), safe saves, audit marker."""

import json
import logging

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.models import AuditLog
from apps.customers.models import Customer
from apps.expenses.models import Expense
from apps.inventory.models import Category, Product

from .build_helpers import PHONE_ON, add_member, make_org, make_user, phone_for

CUSTOMERS = "/api/v1/customers/"
PRODUCTS = "/api/v1/inventory/products/"
EXPENSES = "/api/v1/expenses/"


def body(res):
    return json.loads(res.content)


def code(res):
    b = body(res)
    return b["error"]["code"] if isinstance(b, dict) and "error" in b else None


@override_settings(**PHONE_ON)
class CreatesTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.client_, self.data = phone_for(self.owner, self.org, "full")

    def post(self, url, payload, key="k-1", client=None):
        extra = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return (client or self.client_).post(url, payload, format="json", **extra)

    # ── customer ──
    def test_customer_create_works_and_replays_on_the_same_key(self):
        r1 = self.post(CUSTOMERS, {"name": "Mama Nkechi", "phone": "0803"})
        self.assertEqual(r1.status_code, 201, r1.content)
        r2 = self.post(CUSTOMERS, {"name": "Mama Nkechi", "phone": "0803"})
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(body(r1)["id"], body(r2)["id"])
        self.assertEqual(Customer.objects.filter(organisation=self.org, name="Mama Nkechi").count(), 1)

    def test_same_key_different_body_is_a_conflict_not_a_second_row(self):
        self.post(CUSTOMERS, {"name": "A"})
        r = self.post(CUSTOMERS, {"name": "B"})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(Customer.objects.filter(organisation=self.org).count(), 1)

    def test_missing_or_oversize_key_is_refused(self):
        r = self.post(CUSTOMERS, {"name": "A"}, key=None)
        self.assertEqual((r.status_code, code(r)), (400, "idempotency_key_required"))
        r = self.post(CUSTOMERS, {"name": "A"}, key="x" * 129)
        self.assertEqual((r.status_code, code(r)), (400, "idempotency_key_required"))
        self.assertEqual(Customer.objects.filter(organisation=self.org).count(), 0)

    def test_fields_off_the_input_list_are_refused(self):
        for extra in ({"opening_balance": "5000"}, {"organisation": str(self.org.id)}, {"credit_limit": "100"},
                      {"receivable_account": "x"}):
            r = self.post(CUSTOMERS, {"name": "A", **extra}, key=f"k-{list(extra)[0]}")
            self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"), extra)
        self.assertEqual(Customer.objects.filter(organisation=self.org).count(), 0)

    def test_two_people_with_the_same_key_each_get_their_own_row(self):
        other = make_user("tunde")
        add_member(self.org, other, "manager", "full")
        c2, _ = phone_for(other, self.org, "full", n=2)
        a = self.post(CUSTOMERS, {"name": "Shared"}, key="same")
        b = self.post(CUSTOMERS, {"name": "Shared"}, key="same", client=c2)
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertNotEqual(body(a)["id"], body(b)["id"])

    def test_two_businesses_with_the_same_key_each_get_their_own_row(self):
        org2 = make_org("Second", self.owner)
        c2, _ = phone_for(self.owner, org2, "full", n=2)
        a = self.post(CUSTOMERS, {"name": "Shared"}, key="same")
        b = self.post(CUSTOMERS, {"name": "Shared"}, key="same", client=c2)
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(Customer.objects.get(pk=body(a)["id"]).organisation_id, self.org.id)
        self.assertEqual(Customer.objects.get(pk=body(b)["id"]).organisation_id, org2.id)

    def test_view_level_cannot_create(self):
        c, _ = phone_for(self.owner, self.org, "view", n=2)
        r = self.post(CUSTOMERS, {"name": "A"}, client=c)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_level_too_low"))

    def test_module_rights_still_apply_on_the_phone(self):
        clerk = make_user("clerk")
        add_member(self.org, clerk, "manager", "full", modules="view")
        c, _ = phone_for(clerk, self.org, "full", n=3)
        r = self.post(CUSTOMERS, {"name": "A"}, client=c)
        self.assertEqual(r.status_code, 403, r.content)
        self.assertEqual(Customer.objects.filter(organisation=self.org).count(), 0)

    # ── product ──
    def product_payload(self, **kw):
        return {"sku": "SKU-1", "name": "Rice 50kg", "selling_price": "45000.00", "cost_price": "38000.50",
                "unit_of_measure": "unit", **kw}

    def test_product_create_keeps_exact_money(self):
        r = self.post(PRODUCTS, self.product_payload())
        self.assertEqual(r.status_code, 201, r.content)
        p = Product.objects.get(organisation=self.org, sku="SKU-1")
        from decimal import Decimal
        self.assertEqual(p.selling_price, Decimal("45000.00"))
        self.assertEqual(p.cost_price, Decimal("38000.50"))
        self.assertNotIn("organisation", body(r))

    def test_product_replay_makes_one_row(self):
        self.post(PRODUCTS, self.product_payload())
        self.post(PRODUCTS, self.product_payload())
        self.assertEqual(Product.objects.filter(organisation=self.org, sku="SKU-1").count(), 1)

    def test_product_category_from_another_business_is_refused(self):
        other_org = make_org("Zed Shop", make_user("zed"))
        theirs = Category.objects.create(organisation=other_org, name="Their category")
        r = self.post(PRODUCTS, self.product_payload(category=str(theirs.id)))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_reference"))
        self.assertFalse(Product.objects.filter(organisation=self.org).exists())
        mine = Category.objects.create(organisation=self.org, name="Mine")
        r = self.post(PRODUCTS, self.product_payload(category=str(mine.id)), key="k-2")
        self.assertEqual(r.status_code, 201, r.content)

    def test_product_fields_off_the_list_are_refused(self):
        for extra in ({"quantity_on_hand": "100"}, {"opening_stock": "5"}, {"inventory_account": "x"}):
            r = self.post(PRODUCTS, self.product_payload(**extra), key=f"k-{list(extra)[0]}")
            self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"), extra)

    # ── expense (behind a switch, off by default) ──
    def expense_payload(self, **kw):
        return {"amount": "2500.00", "description": "Diesel", "expense_date": "2026-12-01",
                "payment_method": "cash", **kw}

    def test_expense_is_closed_when_the_switch_is_off(self):
        r = self.post(EXPENSES, self.expense_payload())
        self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"))
        self.assertFalse(Expense.objects.filter(organisation=self.org).exists())

    @override_settings(MOBILE_ALLOW_EXPENSE_CREATE=True, MOBILE_EXPENSE_MAX_AMOUNT="10000")
    def test_expense_limits_when_the_switch_is_on(self):
        for amount in ("0", "-5", "abc", "10000.01", ""):
            r = self.post(EXPENSES, self.expense_payload(amount=amount), key=f"a-{amount}")
            self.assertEqual((r.status_code, code(r)), (400, "invalid_amount"), amount)
        r = self.post(EXPENSES, self.expense_payload(is_income=True), key="inc")
        self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"))
        r = self.post(EXPENSES, self.expense_payload(), key="ok")
        self.assertNotIn(r.status_code, (400, 403), r.content)
        self.assertEqual(Expense.objects.filter(organisation=self.org).count(), 1)
        r = self.post(EXPENSES, self.expense_payload(), key="ok")      # replay
        self.assertEqual(Expense.objects.filter(organisation=self.org).count(), 1)

    @override_settings(MOBILE_ALLOW_EXPENSE_CREATE=True)
    def test_expense_needs_the_full_level(self):
        c, _ = phone_for(self.owner, self.org, "view", n=2)
        r = self.post(EXPENSES, self.expense_payload(), client=c)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_level_too_low"))

    # ── the "made on phone" marker ──
    def test_phone_creates_are_marked_in_the_audit_trail(self):
        r = self.post(CUSTOMERS, {"name": "Marked"})
        cid = body(r)["id"]
        logs = AuditLog.objects.filter(object_id=str(cid))
        self.assertTrue(logs.exists())
        for log in logs:
            marker = log.changes.get("_made_on_phone")
            self.assertIsNotNone(marker, log.changes)
            self.assertEqual(marker["platform"], "android")
            self.assertIn("session", marker)

    def test_desktop_creates_carry_no_marker_and_it_cannot_be_forged(self):
        web = APIClient()
        web.force_authenticate(self.owner)
        web.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        r = web.post(CUSTOMERS, {"name": "Desk", "_made_on_phone": {"session": "x", "platform": "android"}},
                     format="json")
        self.assertEqual(r.status_code, 201, r.content)
        for log in AuditLog.objects.filter(object_id=str(body(r)["id"])):
            self.assertNotIn("_made_on_phone", log.changes)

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
            self.post(CUSTOMERS, {"name": "Quiet"})
            self.client_.get(CUSTOMERS + "?org=bad")
            self.client_.get("/api/v1/sales/invoices/9/delete/")
            self.client_.post(CUSTOMERS, {"name": "x"}, format="json")      # refused: no key
        finally:
            for lg, lvl in zip(loggers, saved):
                lg.removeHandler(handler)
                lg.setLevel(lvl)
        self.assertTrue(seen, "expected some log lines from the refused requests")
        joined = "\n".join(seen)
        self.assertNotIn(access, joined)
        self.assertNotIn(refresh, joined)
