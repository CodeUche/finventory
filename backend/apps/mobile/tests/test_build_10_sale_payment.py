"""Step 10: phone sale and payment (phone_sale_payment_rules.md). Real numbers, real journals."""

import json
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounting.models import FinancialPeriod, JournalEntry, PeriodPostingGrant
from apps.core.models import AuditLog
from apps.customers.models import Customer
from apps.inventory.models import Product, StockItem, Warehouse
from apps.inventory.services import InventoryService
from apps.mobile import allowlist
from apps.mobile.models import MobileDailyTotal
from apps.sales.models import Invoice, SalePayment
from apps.sales.services import SaleService

from .build_helpers import PHONE_ON, make_org, make_user, phone_for

D = Decimal
SALES = "/api/v1/sales/invoices/"


def body(res):
    return json.loads(res.content)


def code(res):
    b = body(res)
    return b["error"]["code"] if isinstance(b, dict) and isinstance(b.get("error"), dict) else None


@override_settings(**PHONE_ON)
class PhoneMoneyBase(TestCase):
    def setUp(self):
        cache.clear()
        self.n = 0
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.customer = Customer.objects.create(organisation=self.org, code="C1", name="Mama Nkechi")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.goods = self.product("G1", price="1000", taxable=False)
        self.client_, _ = phone_for(self.owner, self.org, "full")

    def product(self, sku, price="1000", taxable=True, cost="600", stock="100"):
        p = Product.objects.create(
            organisation=self.org, sku=sku, name=f"P {sku}", product_type="physical", cost_price=D(cost),
            selling_price=D(price), unit_of_measure="unit", is_taxable=taxable,
        )
        InventoryService.record_movement(
            organisation=self.org, product=p, warehouse=self.wh, quantity=D(stock),
            movement_type="purchase_in", unit_cost=D(cost), created_by=self.owner,
        )
        return p

    def key(self):
        self.n += 1
        return f"key-{self.n}"

    def sale_body(self, product=None, qty="2", **over):
        data = {"warehouse_id": str(self.wh.id), "payment_method": "cash",
                "items": [{"product_id": str((product or self.goods).id), "quantity": qty}]}
        data.update(over)
        return data

    def sell(self, data=None, key=None, client=None):
        return (client or self.client_).post(SALES, data or self.sale_body(), format="json",
                                              HTTP_IDEMPOTENCY_KEY=key or self.key())

    def on_hand(self, product=None):
        si = StockItem.objects.filter(organisation=self.org, product=product or self.goods, warehouse=self.wh).first()
        return si.quantity_on_hand if si else D("0")

    def nothing_written(self, invoices=0):
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), invoices)

    def credit_invoice(self, amount="2000"):
        """A credit invoice made the way the desktop does it (the phone cannot make one)."""
        self.n += 1
        p = self.product(f"CR{self.n}", price=amount, taxable=False)
        return SaleService.create_sale(
            organisation=self.org, created_by=self.owner, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": p.id, "quantity": D("1"), "unit_price": D(amount)}],
            payment_method="credit", amount_paid=D("0"), put_balance_on_customer=True,
        )

    def pay(self, invoice, amount, method="cash", key=None, **extra):
        return self.client_.post(f"{SALES}{invoice.id}/pay/", {"amount": amount, "method": method, **extra},
                                 format="json", HTTP_IDEMPOTENCY_KEY=key or self.key())


class SaleTest(PhoneMoneyBase):
    def test_cash_sale_posts_a_balanced_journal_and_moves_stock(self):
        r = self.sell()
        self.assertEqual(r.status_code, 201, r.content)
        inv = Invoice.objects.get(pk=body(r)["id"])
        self.assertEqual((inv.status, inv.total_amount, inv.amount_paid, inv.amount_due),
                         ("paid", D("2000.00"), D("2000.00"), D("0.00")))
        self.assertEqual(self.on_hand(), D("98"))
        je = JournalEntry.objects.get(organisation=self.org, source_type="sale", source_ref=str(inv.id))
        debit = sum(l.debit for l in je.lines.all())
        credit = sum(l.credit for l in je.lines.all())
        self.assertEqual(debit, credit)
        self.assertEqual(debit, D("3200.00"))        # cash 2000 + COGS 1200

    def test_vat_example_e1_and_e2(self):
        taxed = self.product("T1", price="1000", taxable=True)
        r = self.sell(self.sale_body(taxed, qty="3"))
        inv = Invoice.objects.get(pk=body(r)["id"])
        self.assertEqual((inv.subtotal, inv.tax_amount, inv.total_amount), (D("3000.00"), D("225.00"), D("3225.00")))
        odd = self.product("T2", price="1333.33", taxable=True)
        r = self.sell(self.sale_body(odd, qty="1"))
        inv = Invoice.objects.get(pk=body(r)["id"])
        self.assertEqual((inv.tax_amount, inv.total_amount), (D("100.00"), D("1433.33")))

    def test_the_server_sets_price_date_and_number(self):
        r = self.sell()
        inv = Invoice.objects.get(pk=body(r)["id"])
        self.assertEqual(inv.issue_date, timezone.localdate())
        self.assertTrue(inv.invoice_number.startswith("INV-"))
        self.assertEqual(inv.created_by_id, self.owner.id)

    def test_reply_is_whitelisted(self):
        r = self.sell()
        data = body(r)
        spec = allowlist.OUT_INVOICE
        self.assertTrue(set(data) <= set(spec), set(data) - set(spec))
        for line in data["items"]:
            self.assertTrue(set(line) <= set(allowlist._INVOICE_ITEM), set(line))
        text = json.dumps(data)
        for hidden in ("cost_of_goods", "firs_csid", "firs_qr_code", "wht_"):
            self.assertNotIn(hidden, text)

    def test_forbidden_fields_are_refused_and_nothing_is_written(self):
        extras = {
            "tax_rate": "0", "tax_class_id": "x", "unit_price": "1", "discount_percent": "50",
            "issue_date": "2026-01-01", "due_date": "2027-01-01", "is_proforma": True,
            "credit_applied": "100", "wht_amount": "10", "wht_rate_id": "x", "wht_certificate_reference": "x",
            "delivery_charge": "5", "shipping_amount": "5", "adjustment_amount": "-100", "location_id": "x",
            "sold_by": "someone", "allow_unpaid_walk_in": True, "defer_fulfillment": True, "amount_tendered": "9",
            "currency": "USD", "total_amount": "1", "tax_amount": "0", "status": "paid",
        }
        for name, value in extras.items():
            r = self.sell(self.sale_body(**{name: value}))
            self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"), name)
        self.nothing_written()
        self.assertEqual(self.on_hand(), D("100"))

    def test_forbidden_line_fields_are_refused(self):
        for name, value in {"unit_price": "1", "tax_rate": "0", "discount_percent": "10", "batch_id": "x",
                            "modifiers": [], "tax_class_id": "x", "line_total": "1"}.items():
            data = self.sale_body()
            data["items"][0][name] = value
            r = self.sell(data)
            self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"), name)
        self.nothing_written()

    def test_key_is_compulsory_and_replay_makes_one_invoice(self):
        r = self.client_.post(SALES, self.sale_body(), format="json")
        self.assertEqual((r.status_code, code(r)), (400, "idempotency_key_required"))
        first = self.sell(key="same")
        again = self.sell(key="same")
        third = self.sell(key="same")
        self.assertEqual((first.status_code, again.status_code, third.status_code), (201, 201, 201))
        self.assertEqual(body(first)["invoice_number"], body(third)["invoice_number"])
        self.nothing_written(invoices=1)
        self.assertEqual(self.on_hand(), D("98"))
        self.assertEqual(MobileDailyTotal.objects.get().entries, 1)
        other = self.sell(self.sale_body(qty="3"), key="same")
        self.assertEqual(other.status_code, 409)

    def test_level_view_cannot_sell(self):
        c, _ = phone_for(self.owner, self.org, "view", n=2)
        r = self.sell(client=c)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_level_too_low"))

    def test_decimals_negatives_and_bad_numbers_are_refused(self):
        for qty in ("1.005", "0", "-1", "abc", "10000.01"):
            r = self.sell(self.sale_body(qty=qty))
            self.assertEqual((r.status_code, code(r)), (400, "invalid_amount"), qty)
        r = self.sell(self.sale_body(amount_paid="10.001"))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_amount"))
        self.nothing_written()

    def test_other_business_ids_are_refused(self):
        other_owner = make_user("zed")
        other = make_org("Zed", other_owner)
        theirs = Warehouse.objects.create(organisation=other, name="W", is_default=True)
        r = self.sell(self.sale_body(warehouse_id=str(theirs.id)))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_reference"))
        their_customer = Customer.objects.create(organisation=other, code="Z", name="Zed Customer")
        r = self.sell(self.sale_body(customer_id=str(their_customer.id)))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_reference"))
        their_product = Product.objects.create(organisation=other, sku="Z", name="Z", product_type="service",
                                               cost_price=0, selling_price=5, unit_of_measure="unit")
        r = self.sell(self.sale_body(their_product))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_reference"))
        self.nothing_written()

    def test_credit_and_part_paid_sales_are_refused(self):
        r = self.sell(self.sale_body(payment_method="credit", customer_id=str(self.customer.id)))
        self.assertEqual((r.status_code, code(r)), (422, "credit_sale_not_on_phone"))
        r = self.sell(self.sale_body(customer_id=str(self.customer.id), amount_paid="500.00"))
        self.assertEqual(r.status_code, 422, r.content)
        self.nothing_written()
        self.assertEqual(self.on_hand(), D("100"))
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).outstanding_balance, D("0"))
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="sale").exists())
        # the refused write left no key behind: the same key works for a good body
        r = self.sell(self.sale_body(customer_id=str(self.customer.id)), key="retry")
        self.assertEqual(r.status_code, 201)

    @override_settings(MOBILE_ALLOW_CREDIT_SALE=True)
    def test_credit_switch_on_still_respects_the_customer_limit(self):
        data = self.sale_body(payment_method="credit", customer_id=str(self.customer.id))
        r = self.sell(data)                                   # limit 0 means no phone credit
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("Credit limit", body(r)["error"])
        self.nothing_written()
        Customer.objects.filter(pk=self.customer.pk).update(credit_limit=D("1999.99"))
        self.assertEqual(self.sell(data).status_code, 422)    # 2,000 would pass the limit
        self.nothing_written()
        Customer.objects.filter(pk=self.customer.pk).update(credit_limit=D("2000.00"))
        r = self.sell(data)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).outstanding_balance, D("2000.00"))
        part = self.sell(self.sale_body(customer_id=str(self.customer.id), amount_paid="500.00"))
        self.assertEqual(part.status_code, 422, part.content)   # balance would be 3,500, limit 2,000

    def test_unpaid_walk_in_cash_sale_is_refused(self):
        r = self.sell(self.sale_body(amount_paid="0"))
        self.assertEqual(r.status_code, 422, r.content)
        self.nothing_written()

    def test_other_currency_business_is_refused(self):
        from apps.tenancy.models import Organisation
        Organisation.objects.filter(pk=self.org.pk).update(currency="USD")
        r = self.sell()
        self.assertEqual((r.status_code, code(r)), (422, "currency_not_supported_on_phone"))

    def test_notes_are_short_text_only(self):
        r = self.sell(self.sale_body(notes="x" * 201))
        self.assertEqual((r.status_code, code(r)), (400, "invalid_notes"))
        r = self.sell(self.sale_body(notes="for the shop"))
        self.assertEqual(r.status_code, 201)

    def test_audit_line_carries_the_phone_marker(self):
        r = self.sell()
        logs = AuditLog.objects.filter(model_name="Invoice", object_id=body(r)["id"])
        self.assertTrue(logs.exists())
        for log in logs:
            self.assertIn("_made_on_phone", log.changes)

    def test_a_sale_is_refused_if_the_audit_line_cannot_be_saved(self):
        with mock.patch("apps.core.models.AuditLog.log", side_effect=RuntimeError("disk full")):
            r = self.sell()
        self.assertGreaterEqual(r.status_code, 400)
        self.nothing_written()
        self.assertEqual(self.on_hand(), D("100"))

    def test_a_sale_is_refused_if_the_marker_is_missing(self):
        with mock.patch("apps.core.models.AuditLog.log", return_value=None):
            r = self.sell()
        self.assertEqual(r.status_code, 422, r.content)
        self.nothing_written()
        self.assertEqual(self.on_hand(), D("100"))
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="sale").exists())

    def test_it_is_the_one_desktop_posting_path(self):
        real = SaleService.create_sale
        with mock.patch.object(SaleService, "create_sale", side_effect=real) as spy:
            self.assertEqual(self.sell().status_code, 201)
        self.assertEqual(spy.call_count, 1)
        import pathlib
        import apps.mobile as pkg
        root = pathlib.Path(pkg.__file__).parent
        for path in root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for banned in ("JournalEntry", "post_journal_entry"):
                self.assertNotIn(banned, text, f"{path.name} must not post to the ledger itself")

    def test_invoice_number_collision_is_a_clean_retryable_409(self):
        first = self.sell()
        taken = body(first)["invoice_number"]
        with mock.patch.object(Invoice, "generate_number", return_value=taken):
            r = self.sell(key="collide")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertTrue(body(r).get("retry"))
        self.nothing_written(invoices=1)
        r = self.sell(key="collide")                      # same key, no collision now
        self.assertEqual(r.status_code, 201, r.content)
        self.nothing_written(invoices=2)


class CeilingTest(PhoneMoneyBase):
    def big(self, price):
        return self.product(f"B{price}", price=price, taxable=False, cost="1", stock="5")

    def test_sale_at_the_limit_passes_and_one_kobo_over_is_refused(self):
        ok = self.sell(self.sale_body(self.big("1000000.00"), qty="1"))
        self.assertEqual(ok.status_code, 201, ok.content)
        over = self.sell(self.sale_body(self.big("1000000.01"), qty="1"))
        self.assertEqual(over.status_code, 422, over.content)
        self.assertIn("phone limit", body(over)["error"])
        self.nothing_written(invoices=1)

    def test_vat_counts_toward_the_limit(self):
        taxed = self.product("TV", price="940000.00", taxable=True, cost="1", stock="5")   # 1,010,500 with VAT
        r = self.sell(self.sale_body(taxed, qty="1"))
        self.assertEqual(r.status_code, 422, r.content)
        self.nothing_written()

    @override_settings(MOBILE_DAILY_MAX_AMOUNT="3000", MOBILE_SALE_MAX_AMOUNT="2000")
    def test_daily_cap_stops_the_next_sale_and_rollback_does_not_count(self):
        self.assertEqual(self.sell(self.sale_body(qty="2")).status_code, 201)            # 2,000
        self.assertEqual(self.sell(self.sale_body(qty="3")).status_code, 422)            # over one-sale limit
        self.assertEqual(MobileDailyTotal.objects.get().total, D("2000.00"))
        r = self.sell(self.sale_body(qty="2"))                                           # 4,000 > 3,000
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(self.sell(self.sale_body(qty="1")).status_code, 201)            # 3,000 exactly
        self.assertEqual(MobileDailyTotal.objects.get().total, D("3000.00"))
        self.assertEqual(self.sell(self.sale_body(qty="1")).status_code, 422)

    @override_settings(MOBILE_DAILY_MAX_COUNT=2)
    def test_daily_count_cap(self):
        self.assertEqual(self.sell(self.sale_body(qty="1")).status_code, 201)
        self.assertEqual(self.sell(self.sale_body(qty="1")).status_code, 201)
        self.assertEqual(self.sell(self.sale_body(qty="1")).status_code, 422)

    def test_defaults_are_the_tax_adviser_numbers(self):
        from config.settings import base
        self.assertEqual((base.MOBILE_SALE_MAX_AMOUNT, base.MOBILE_PAYMENT_MAX_AMOUNT, base.MOBILE_DAILY_MAX_AMOUNT),
                         ("1000000", "1000000", "3000000"))
        self.assertFalse(base.MOBILE_ALLOW_CREDIT_SALE)


class PeriodAndDateTest(PhoneMoneyBase):
    def lock_this_month(self, grant=False):
        today = timezone.localdate()
        period = FinancialPeriod.objects.create(organisation=self.org, year=today.year, month=today.month,
                                                is_locked=True)
        if grant:
            PeriodPostingGrant.objects.create(organisation=self.org, period=period, user=self.owner,
                                              expires_at=timezone.now() + timedelta(hours=1))

    def test_locked_month_refuses_sale_and_payment(self):
        credit = self.credit_invoice()
        self.lock_this_month()
        r = self.sell()
        self.assertEqual((r.status_code, code(r)), (422, "period_locked"))
        r = self.pay(credit, "100.00")
        self.assertEqual((r.status_code, code(r)), (422, "period_locked"))
        self.assertEqual(SalePayment.objects.filter(invoice=credit).count(), 0)
        self.assertEqual(self.on_hand(), D("100"))

    def test_a_posting_grant_does_not_open_a_locked_month_on_the_phone(self):
        credit = self.credit_invoice()
        self.lock_this_month(grant=True)
        self.assertEqual(code(self.sell()), "period_locked")
        self.assertEqual(code(self.pay(credit, "100.00")), "period_locked")
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 1)

    @override_settings(TIME_ZONE="Africa/Lagos")
    def test_sale_at_0030_lagos_is_dated_in_the_new_month(self):
        frozen = datetime(2026, 12, 31, 23, 30, tzinfo=dt_timezone.utc)         # 00:30 on 1 Jan in Lagos
        with mock.patch("django.utils.timezone.now", return_value=frozen):
            r = self.sell()
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Invoice.objects.get(pk=body(r)["id"]).issue_date.isoformat(), "2027-01-01")


class PaymentTest(PhoneMoneyBase):
    def test_part_then_rest_posts_receipts_that_balance(self):
        inv = self.credit_invoice("2000")
        r = self.pay(inv, "800.00", "bank_transfer", reference="TRF 1")
        self.assertEqual(r.status_code, 201, r.content)
        data = body(r)
        self.assertTrue(set(data) <= set(allowlist.OUT_PAYMENT), set(data) - set(allowlist.OUT_PAYMENT))
        self.assertEqual((D(data["invoice_amount_paid"]), D(data["invoice_amount_due"]), data["invoice_status"]),
                         (D("800"), D("1200"), "partially_paid"))
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).outstanding_balance, D("1200.00"))
        r = self.pay(inv, "1200.00", "cash")
        self.assertEqual(r.status_code, 201, r.content)
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.amount_due), ("paid", D("0.00")))
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).outstanding_balance, D("0.00"))
        for pay in SalePayment.objects.filter(invoice=inv):
            je = JournalEntry.objects.get(organisation=self.org, source_ref=str(pay.id))
            self.assertEqual(sum(l.debit for l in je.lines.all()), sum(l.credit for l in je.lines.all()))
            self.assertEqual(sum(l.debit for l in je.lines.all()), pay.amount)
            self.assertTrue(AuditLog.objects.filter(model_name="SalePayment", object_id=str(pay.id)).exists())

    def test_over_balance_paid_cheque_and_other_methods_are_refused(self):
        inv = self.credit_invoice("2000")
        self.assertEqual(code(self.pay(inv, "2000.01")), "exceeds_balance")
        for method in ("cheque", "credit_applied", "card", ""):
            self.assertEqual(code(self.pay(inv, "10.00", method)), "invalid_payment_method", method)
        for amount in ("100.005", "0", "-5", "abc"):
            self.assertEqual(code(self.pay(inv, amount)), "invalid_amount", amount)
        self.assertEqual(code(self.pay(inv, "1000000.01")), "above_phone_limit")
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 0)
        self.assertEqual(self.pay(inv, "2000.00").status_code, 201)
        r = self.pay(inv, "1.00")
        self.assertEqual((r.status_code, code(r)), (422, "invoice_not_payable"))

    def test_forbidden_payment_fields(self):
        inv = self.credit_invoice("2000")
        for name, value in {"wht_amount": "5", "wht_rate_id": "x", "cheque_number": "1", "notes": "n",
                            "received_at": "2026-01-01", "date": "2026-01-01"}.items():
            r = self.pay(inv, "10.00", **{name: value})
            self.assertEqual((r.status_code, code(r)), (400, "field_not_allowed_on_phone"), name)
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 0)

    def test_voided_proforma_and_returned_invoices_are_refused(self):
        inv = self.credit_invoice("2000")
        for state in ("voided", "proforma", "returned", "draft", "paid"):
            Invoice.objects.filter(pk=inv.pk).update(status=state)
            r = self.pay(inv, "10.00", key=f"k-{state}")
            self.assertEqual((r.status_code, code(r)), (422, "invoice_not_payable"), state)

    def test_another_business_invoice_is_not_found(self):
        other_owner = make_user("zed")
        other = make_org("Zed", other_owner)
        their_wh = Warehouse.objects.create(organisation=other, name="W", is_default=True)
        their_product = Product.objects.create(organisation=other, sku="Z", name="Z", product_type="service",
                                               cost_price=0, selling_price=100, unit_of_measure="unit")
        theirs = Invoice.objects.create(
            organisation=other, invoice_number="INV-ZZZZ-000001", status="confirmed", warehouse=their_wh,
            issue_date=timezone.localdate(), subtotal=D("100"), discount_amount=D("0"), tax_amount=D("0"),
            total_amount=D("100"), amount_paid=D("0"), amount_due=D("100"), created_by=other_owner)
        r = self.client_.post(f"{SALES}{theirs.id}/pay/", {"amount": "10.00", "method": "cash"}, format="json",
                              HTTP_IDEMPOTENCY_KEY="x1")
        self.assertEqual(r.status_code, 404, r.content)
        self.assertEqual(self.client_.post(f"{SALES}not-a-uuid/pay/", {"amount": "10.00", "method": "cash"},
                                           format="json", HTTP_IDEMPOTENCY_KEY="x2").status_code, 404)

    def test_payment_replay_posts_once_and_missing_key_is_refused(self):
        inv = self.credit_invoice("2000")
        r = self.client_.post(f"{SALES}{inv.id}/pay/", {"amount": "10.00", "method": "cash"}, format="json")
        self.assertEqual(code(r), "idempotency_key_required")
        for _ in range(3):
            self.assertEqual(self.pay(inv, "500.00", key="pay-1").status_code, 201)
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 1)
        self.assertEqual(self.pay(inv, "600.00", key="pay-1").status_code, 409)

    def test_view_level_cannot_pay(self):
        inv = self.credit_invoice("2000")
        c, _ = phone_for(self.owner, self.org, "view", n=2)
        r = c.post(f"{SALES}{inv.id}/pay/", {"amount": "10.00", "method": "cash"}, format="json",
                   HTTP_IDEMPOTENCY_KEY="v1")
        self.assertEqual((r.status_code, code(r)), (403, "mobile_level_too_low"))

    @override_settings(MOBILE_PAYMENT_MAX_AMOUNT="1000", MOBILE_DAILY_MAX_AMOUNT="1500")
    def test_payment_limits(self):
        inv = self.credit_invoice("5000")
        r = self.pay(inv, "1000.01")
        self.assertEqual((r.status_code, code(r)), (422, "above_phone_limit"))
        self.assertIn("phone limit of 1,000.00 for one payment", body(r)["error"]["message"])
        self.assertEqual(self.pay(inv, "1000.00").status_code, 201)
        r = self.pay(inv, "1000.00")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 1)

    def test_a_payment_is_refused_if_the_marker_is_missing(self):
        inv = self.credit_invoice("2000")
        with mock.patch("apps.core.models.AuditLog.log", return_value=None):
            r = self.pay(inv, "100.00")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 0)
        inv.refresh_from_db()
        self.assertEqual(inv.amount_paid, D("0.00"))


class LagosBootCheckTest(TestCase):
    def test_phone_api_refuses_to_boot_on_a_non_lagos_clock(self):
        from .test_build_07_config import boot
        key = {"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50,
               "MOBILE_CODE_HMAC_KEY": "h" * 50}
        bad = boot({**key, "TIME_ZONE": "UTC"})
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("TIME_ZONE", bad.stderr)
        good = boot({**key, "TIME_ZONE": "Africa/Lagos"})
        self.assertEqual(good.returncode, 0, good.stderr[-600:])


class PeerReviewFixesTest(PhoneMoneyBase):
    def test_product_read_reply_carries_tax_type(self):
        p = self.product("INC", price="1075", taxable=True)
        Product.objects.filter(pk=p.pk).update(tax_type="inclusive")
        r = self.client_.get(f"/api/v1/inventory/products/{p.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(body(r)["tax_type"], "inclusive")

    def test_inclusive_product_total_is_the_price_with_vat_inside(self):
        p = self.product("INC2", price="1075", taxable=True)
        Product.objects.filter(pk=p.pk).update(tax_type="inclusive")
        r = self.sell(self.sale_body(p, qty="1"))
        self.assertEqual(r.status_code, 201, r.content)
        d = body(r)
        self.assertEqual((D(str(d["total_amount"])), D(str(d["tax_amount"]))), (D("1075.00"), D("75.00")))

    def test_reply_says_vat_charged_and_each_line_treatment(self):
        taxed = self.product("TX", price="1000", taxable=True)
        d = body(self.sell(self.sale_body(taxed, qty="1")))
        self.assertIs(d["vat_charged"], True)
        self.assertEqual(d["items"][0]["tax_treatment"], "Standard rate")
        d2 = body(self.sell(self.sale_body(self.goods, qty="1")))
        self.assertEqual(d2["items"][0]["tax_treatment"], "No VAT")

    def test_inactive_product_is_refused_and_nothing_is_written(self):
        Product.objects.filter(pk=self.goods.pk).update(is_active=False)
        r = self.sell()
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(code(r), "product_inactive")
        self.nothing_written()

    def test_an_error_in_the_lock_check_counts_as_locked(self):
        with mock.patch("apps.accounting.services.AccountingService.is_period_locked",
                        side_effect=RuntimeError("db hiccup")):
            r = self.sell()
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(code(r), "period_locked")
        self.nothing_written()

    def test_cleanup_removes_old_daily_totals_only(self):
        from django.core.management import call_command
        today = timezone.localdate()
        old = MobileDailyTotal.objects.create(user=self.owner, organisation=self.org,
                                              day=today - timedelta(days=100), total=D("5"), entries=1)
        recent = MobileDailyTotal.objects.create(user=self.owner, organisation=self.org,
                                                 day=today - timedelta(days=10), total=D("5"), entries=1)
        call_command("cleanup_mobile_sessions")
        ids = set(MobileDailyTotal.objects.values_list("id", flat=True))
        self.assertNotIn(old.id, ids)
        self.assertIn(recent.id, ids)
