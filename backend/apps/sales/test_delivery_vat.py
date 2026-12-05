"""
Delivery-charge VAT (work package C), the accountant's worked examples turned into tests exactly as written.

Goods 1,000 + delivery 100 at 7.5%: VAT 82.50 (75 on the goods, 7.50 on the delivery), total 1,182.50.

  Sale:    DR AR 1,182.50   CR Sales 1,000   CR Delivery income 100   CR Output VAT 82.50
  Void:    the exact reverse
  Return of the goods only (delivery kept, already delivered):
           DR Sales returns 1,000   DR Output VAT 75   CR AR 1,075      (delivery VAT 7.50 stays in output VAT)
  Return with the delivery refunded too (merchant at fault / cancelled before dispatch), additionally:
           DR Delivery income 100   DR Output VAT 7.50   CR AR 107.50

The Output VAT figure (apps.tax.vat.compute_vat) and the e-invoice credit note must agree with the ledger.
"""
from decimal import Decimal

from django.utils import timezone

from apps.accounting.foundation_accounts import delivery_income_account
from apps.accounting.models import JournalLine
from apps.sales.models import Invoice, SaleReturn
from apps.sales.test_new_sale_and_invoice import URL
from apps.sales.test_vat_follows_ledger import VatBase

D = Decimal
REASON = {"reason_code": "customer_cancelled", "reason_note": "Customer changed their mind"}


class DeliveryVatBase(VatBase):
    def book(self, **over):
        """1 x 1,000 taxed service + 100 delivery, raised on credit so Accounts Receivable carries it."""
        body = {"items": [self.line(self.taxed_service, 1, "1000")], "shipping_amount": "100",
                "payment_method": "credit", "amount_paid": "0"}
        body.update(over)
        return self.ok(**body)

    def lines_of(self, entry):
        """{role: (debit, credit)} for one journal entry, by the names the accountant uses."""
        names = {
            self.acct("ar").id: "ar", self.acct("revenue").id: "sales", self.acct("vat").id: "vat",
            delivery_income_account(self.org).id: "delivery",
        }
        out = {}
        for ln in entry.lines.all():
            key = names.get(ln.account_id, f"other:{ln.account.code}")
            d, c = out.get(key, (D("0"), D("0")))
            out[key] = (d + ln.debit, c + ln.credit)
        return out

    def net(self, role):
        a = delivery_income_account(self.org) if role == "delivery" else self.acct("revenue" if role == "sales" else role)
        rows = JournalLine.objects.filter(account=a, journal_entry__organisation=self.org)
        return sum((r.debit - r.credit for r in rows), D("0"))

    def do_return(self, inv, **extra):
        item = inv.items.get()
        return self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], **extra}, format="json")


class DefaultAndLedgerTests(DeliveryVatBase):
    def test_the_switch_ships_on(self):
        from apps.sales import rules
        self.assertTrue(rules.delivery_vat_follows_goods())

    def test_the_delivery_income_account_is_mapped_for_a_new_organisation(self):
        from apps.accounting.models import AccountMapping
        m = AccountMapping.objects.get(organisation=self.org)
        self.assertIsNotNone(m.shipping_income_account_id)
        self.assertEqual(m.shipping_income_account.code, "4090")

    def test_the_sale_entry_matches_the_accountants_example(self):
        inv = self.book()
        self.assertEqual((inv.shipping_amount, inv.shipping_tax_amount, inv.tax_amount, inv.total_amount),
                         (D("100"), D("7.50"), D("82.50"), D("1182.50")))
        e = self.entries("sale", inv.id)[0]
        self.assertEqual(self.lines_of(e), {
            "ar": (D("1182.50"), D("0")), "sales": (D("0"), D("1000")),
            "delivery": (D("0"), D("100")), "vat": (D("0"), D("82.50"))})
        self.assert_all_balanced()
        self.assert_agrees(timezone.localdate(), timezone.localdate(), "82.50")

    def test_void_is_the_exact_reverse(self):
        inv = self.book()
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "entered_by_mistake",
                                                      "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        for role in ("ar", "sales", "vat", "delivery"):
            self.assertEqual(self.net(role), D("0"), role)
        self.assert_all_balanced()
        self.assert_agrees(timezone.localdate(), timezone.localdate(), "0")

    def test_a_refund_deposit_on_such_an_invoice_does_not_touch_delivery_vat(self):
        """Money taken in advance on a fulfil-later invoice is a deposit; giving part of it back moves no
        revenue, delivery income or VAT figure."""
        inv = self.book(payment_method="cash", amount_paid="500", defer_fulfillment=True)
        vat_before, delivery_before = self.net("vat"), self.net("delivery")
        self.assertEqual(-vat_before, D("82.50"))
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", {"amount": "200", "method": "cash", **REASON},
                            format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(self.net("vat"), vat_before)
        self.assertEqual(self.net("delivery"), delivery_before)
        inv.refresh_from_db()
        self.assertEqual((inv.shipping_tax_amount, inv.total_amount), (D("7.50"), D("1182.50")))
        self.assert_all_balanced()

    def test_a_void_with_delivery_after_a_deposit_reverses_the_delivery_vat_exactly(self):
        inv = self.book(payment_method="cash", amount_paid="500", defer_fulfillment=True)
        res = self.api.post(f"{URL}{inv.id}/void/", REASON, format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        for role in ("vat", "delivery", "sales"):
            self.assertEqual(self.net(role), D("0"), role)
        self.assert_all_balanced()


class ReturnTests(DeliveryVatBase):
    def test_return_of_goods_only_leaves_the_delivery_vat_in_output_vat(self):
        inv = self.book()
        res = self.do_return(inv)
        self.assertIn(res.status_code, (200, 201), getattr(res, "data", None))
        e = self.entries("sale_return")[0]
        self.assertEqual(self.lines_of(e), {
            "sales": (D("1000"), D("0")), "vat": (D("75"), D("0")), "ar": (D("0"), D("1075"))})
        self.assertEqual(-self.net("vat"), D("7.50"))
        self.assertEqual(-self.net("delivery"), D("100"))
        today = timezone.localdate()
        self.assert_agrees(today, today, "7.50")                 # VAT function == ledger
        self.assertEqual(D(res.data["delivery_refund_amount"]), D("0"))

    def test_return_with_the_delivery_refunded_also_reverses_delivery_income_and_its_vat(self):
        inv = self.book()
        res = self.do_return(inv, refund_delivery=True)
        self.assertIn(res.status_code, (200, 201), getattr(res, "data", None))
        e = self.entries("sale_return")[0]
        # the goods part (1,000 + 75) plus the accountant's "additionally" part (100 + 7.50 = 107.50), one entry
        self.assertEqual(self.lines_of(e), {
            "sales": (D("1000"), D("0")), "delivery": (D("100"), D("0")), "vat": (D("82.50"), D("0")),
            "ar": (D("0"), D("1182.50"))})
        for role in ("ar", "sales", "vat", "delivery"):
            self.assertEqual(self.net(role), D("0"), role)
        today = timezone.localdate()
        self.assert_agrees(today, today, "0")
        self.assertEqual((D(res.data["delivery_refund_amount"]), D(res.data["delivery_tax_refund"])), (D("100"), D("7.50")))
        self.assertEqual(D(res.data["total_refund"]), D("1182.50"))
        self.assert_all_balanced()

    def test_the_delivery_can_only_be_refunded_once(self):
        inv = self.book(items=[self.line(self.taxed_service, 2, "1000")], shipping_amount="100")
        item = inv.items.get()
        body = {"items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], "refund_delivery": True}
        first = self.api.post(f"{URL}{inv.id}/process_return/", body, format="json")
        self.assertIn(first.status_code, (200, 201), getattr(first, "data", None))
        second = self.api.post(f"{URL}{inv.id}/process_return/", body, format="json")
        self.assertEqual(second.status_code, 422, getattr(second, "data", None))
        self.assertIn("delivery", second.data["error"].lower())
        self.assertEqual(Invoice.objects.get(id=inv.id).returns.count(), 1)

    def test_a_cash_paid_invoice_refunds_the_delivery_in_cash_too(self):
        inv = self.book(payment_method="cash", amount_paid="1182.50")
        res = self.do_return(inv, refund_delivery=True, refund_method="cash")
        self.assertIn(res.status_code, (200, 201), getattr(res, "data", None))
        self.assertEqual(self.gl("cash"), D("0"))
        for role in ("sales", "vat", "delivery"):
            self.assertEqual(self.net(role), D("0"), role)

    def test_a_delivery_refund_on_an_invoice_with_no_delivery_vat_gives_back_the_charge_and_no_vat(self):
        """An invoice raised with no delivery VAT still has a delivery charge to give back, but no VAT."""
        from django.test import override_settings
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=False):
            inv = self.book()
        self.assertEqual(inv.shipping_tax_amount, D("0"))
        res = self.do_return(inv, refund_delivery=True)
        self.assertIn(res.status_code, (200, 201), getattr(res, "data", None))
        self.assertEqual((D(res.data["delivery_refund_amount"]), D(res.data["delivery_tax_refund"])), (D("100"), D("0")))

    def test_the_e_invoice_credit_note_carries_the_delivery_and_its_vat(self):
        from apps.einvoicing.services import InvoiceJsonSerializer
        inv = self.book()
        res = self.do_return(inv, refund_delivery=True)
        sr = SaleReturn.objects.get(id=res.data["id"])
        p = InvoiceJsonSerializer.build_credit_note_payload(sr, "S", "B", {str(self.taxed_service.id): "I"}, "IRN-1")
        self.assertEqual(Decimal(str(p["tax_inclusive_amount"])), D("1182.50"))
        self.assertEqual(Decimal(str(p["tax_amount"])), D("82.50"))
        self.assertEqual(Decimal(str(p["tax_exclusive_amount"])), D("1100"))
        delivery_lines = [i for i in p["items"] if i.get("description") == "Delivery charge"]
        self.assertEqual(len(delivery_lines), 1)
        self.assertEqual(Decimal(str(delivery_lines[0]["tax_amount"])), D("7.50"))

    def test_a_kept_delivery_credit_note_credits_no_delivery(self):
        from apps.einvoicing.services import InvoiceJsonSerializer
        inv = self.book()
        res = self.do_return(inv)
        sr = SaleReturn.objects.get(id=res.data["id"])
        p = InvoiceJsonSerializer.build_credit_note_payload(sr, "S", "B", {str(self.taxed_service.id): "I"}, "IRN-1")
        self.assertEqual(Decimal(str(p["tax_inclusive_amount"])), D("1075"))
        self.assertEqual(Decimal(str(p["tax_amount"])), D("75"))
        self.assertFalse([i for i in p["items"] if i.get("description") == "Delivery charge"])


from apps.sales.test_wpa_refunds import WpaBase, REQ_URL   # noqa: E402


class VoidApprovalWithDeliveryVat(WpaBase):
    """WP-A's void approval on an invoice that carries delivery VAT: when the manager approves, the delivery
    income and its VAT reverse exactly, and the refund goes out as 2060 -> cash (delivery VAT untouched by it)."""

    def test_a_manager_approved_void_reverses_delivery_income_and_vat_exactly(self):
        inv = self.ok(items=[self.line(self.taxed_service, 1, "1000")], shipping_amount="100", payment_method="cash",
                      amount_paid="500", defer_fulfillment=True)
        self.assertEqual((inv.shipping_tax_amount, inv.total_amount), (D("7.50"), D("1182.50")))
        res = self.void(inv, self.c_api)                              # the cashier can only ask
        self.assertEqual(res.status_code, 202, getattr(res, "data", None))
        delivery = delivery_income_account(self.org)
        self.assertEqual(self.net(self.acct("vat"), credit_positive=True), D("82.50"))   # nothing reversed yet
        res = self.m_api.post(f"{REQ_URL}{self.pending(inv).id}/approve/", {}, format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        inv.refresh_from_db()
        self.assertEqual(inv.status, "voided")
        self.assertEqual(self.net(self.acct("vat")), D("0"))
        self.assertEqual(self.net(self.acct("deposits")), D("0"))
        self.assertEqual(self.net(delivery), D("0"))
        self.assertEqual(self.gl("cash"), D("0"))
        self.assertEqual(self.p2060(), D("0"))
        self.assert_all_balanced()
