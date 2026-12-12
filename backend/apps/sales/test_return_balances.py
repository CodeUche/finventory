"""
A return takes the returned goods off what the invoice says is still owed.

It used to credit Accounts Receivable in the ledger and leave invoice.amount_due alone, so the
customer could still be charged for goods already back, and AR Aging overstated.

The sale used here: 2 x 500 of a taxed service = 1,000 + VAT 75 = 1,075.
"""
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from apps.core.rls_testing import as_app_role
from apps.payments.providers import PaymentProviderError
from apps.payments.services import PaymentService
from apps.reports.services import ReportService
from apps.sales import refunds
from apps.sales.models import Invoice, SalePayment, SaleReturn
from apps.sales.test_new_sale_and_invoice import URL
from apps.sales.test_sales_ledger import D, LedgerBase
from apps.sales.test_wpd_cash_handling import CHQ_URL


class ReturnBalanceBase(LedgerBase):
    def book(self, method="credit", paid="0", **over):
        body = {"items": [self.line(self.taxed_service, 2, "500")], "payment_method": method,
                "amount_paid": paid}
        body.update(over)
        return self.ok(**body)

    def give_back(self, inv, qty=1, **extra):
        item = inv.items.get()
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": str(qty)}], **extra}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        inv.refresh_from_db()
        return res

    def try_pay(self, inv, amount):
        return self.api.post(f"{URL}{inv.id}/pay/", {"amount": str(amount), "method": "cash"}, format="json")

    def assert_agrees(self, inv, due, status=None):
        """Invoice, AR Aging, Sales by Customer, statement, customer record and ledger."""
        inv.refresh_from_db()
        due = D(due)
        self.assertEqual(inv.amount_due, due, "invoice amount_due")
        if status:
            self.assertEqual(inv.status, status)
        self.assertEqual(D(self.api.get(f"{URL}{inv.id}/").data["amount_due"]), due, "invoice screen / PDF")
        self.assertEqual(ReportService.ar_aging(self.org)["total_outstanding"], due, "AR Aging")
        rows = ReportService.sales_by_customer(self.org, None, None)
        self.assertEqual(sum(r["amount_outstanding"] for r in rows), due, "Sales by Customer")
        today = timezone.localdate()
        drill = ReportService.customer_invoices(self.org, self.customer.id, None, None)
        self.assertEqual(sum(r["amount_due"] for r in drill), due, "Sales by Customer invoices")
        res = self.api.get(f"/api/v1/customers/{self.customer.id}/statement/",
                           {"date_from": str(today.replace(day=1)), "date_to": str(today)})
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(D(res.data["invoices"][0]["amount_due"]), due, "statement invoice line")


class ReturnReducesBalanceTests(ReturnBalanceBase):
    def test_half_of_a_credit_sale_returned_to_account(self):
        inv = self.book()
        self.give_back(inv)
        self.assert_agrees(inv, "537.50", "credit")
        self.assert_subledgers()
        self.assertEqual(self.gl("ar"), D("537.50"))

    def test_returned_goods_cannot_be_charged_for(self):
        inv = self.book()
        self.give_back(inv)
        self.assertEqual(self.try_pay(inv, "1075.00").status_code, 422)
        self.pay(inv, "537.50")
        self.assert_agrees(inv, "0", "paid")
        self.assertEqual(self.gl("ar"), D("0"))
        self.assert_subledgers()

    def test_fully_returned_unpaid_credit_sale_owes_nothing(self):
        inv = self.book()
        self.give_back(inv, 2)
        self.assert_agrees(inv, "0", "returned")
        self.assert_subledgers()

    def test_paid_cash_sale_returned_for_cash(self):
        inv = self.book("cash", "1075")
        self.give_back(inv, 2, refund_method="cash")
        self.assert_agrees(inv, "0", "returned")
        self.assert_subledgers()
        self.assertEqual(self.gl("ar"), D("0"))

    def test_part_paid_fully_returned_pays_back_what_was_paid_and_clears_the_rest(self):
        inv = self.book("cash", "500")
        self.give_back(inv, 2, refund_method="cash")
        self.assert_agrees(inv, "0", "returned")
        self.assertEqual(sum(p.amount for p in inv.payments.all()), D("0"))     # 500 in, 500 back
        self.assert_subledgers()

    def test_part_paid_half_returned_to_account(self):
        inv = self.book("cash", "500")
        self.give_back(inv, refund_method="account")
        self.assert_agrees(inv, "37.50", "partially_paid")
        self.assert_subledgers()

    def test_part_paid_half_returned_for_cash_still_owes_for_what_was_kept(self):
        inv = self.book("cash", "500")
        self.give_back(inv, refund_method="cash")               # 500 back, 37.50 off the debt
        self.assert_agrees(inv, "537.50", "partially_paid")
        self.assert_subledgers()

    def test_part_paid_half_returned_as_store_credit(self):
        inv = self.book("cash", "500")
        self.give_back(inv, refund_method="store_credit")       # 500 to store credit, 37.50 off the debt
        self.assert_agrees(inv, "537.50", "partially_paid")

    def test_delivery_charge_kept_is_still_owed_and_can_be_paid(self):
        inv = self.book(shipping_amount="100")                  # + 100 delivery + 7.50 VAT
        self.give_back(inv, 2)
        self.assert_agrees(inv, "107.50", "returned")
        self.assert_subledgers()
        self.assertEqual(self.try_pay(inv, "1000").status_code, 422)
        self.pay(inv, "107.50")
        self.assertEqual((inv.status, inv.amount_due), ("returned", D("0")))
        self.assert_subledgers()

    def test_online_payment_is_offered_only_while_something_is_owed(self):
        inv = self.book(shipping_amount="100")
        self.give_back(inv, 2)
        PaymentService._assert_payable(inv)                     # delivery still owed
        self.pay(inv, "107.50")
        with self.assertRaises(PaymentProviderError):
            PaymentService._assert_payable(inv)

    def test_invoice_with_a_return_cannot_be_voided(self):
        inv = self.book()
        self.give_back(inv)
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "customer_cancelled",
                                                     "reason_note": "Changed their mind"}, format="json")
        self.assertGreaterEqual(res.status_code, 400)
        self.assert_agrees(inv, "537.50", "credit")

    def test_tax_withheld_on_a_part_payment_then_returned_for_cash(self):
        inv = self.book()
        res = self.api.post(f"{URL}{inv.id}/pay/", {"amount": "537.50", "method": "bank_transfer",
                                                    "wht_rate_percent": "5", "wht_amount": "25.00"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.give_back(inv, 2, refund_method="cash")
        self.assertEqual((inv.status, inv.amount_due), ("returned", D("0")))

    def test_second_return_works_from_the_new_balance(self):
        inv = self.book()
        self.give_back(inv)
        self.give_back(inv)
        self.assert_agrees(inv, "0", "returned")
        self.assert_subledgers()


class RepairReturnBalancesTests(ReturnBalanceBase):
    def run_command(self, *args):
        out = StringIO()
        call_command("repair_return_balances", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing_apply_fixes_and_a_second_run_finds_nothing(self):
        inv = self.book()
        self.give_back(inv)
        untouched = self.book("cash", "1075")
        Invoice.objects.filter(pk=inv.pk).update(amount_due=D("1075"))     # as the old code left it

        out = self.run_command()
        self.assertIn(inv.invoice_number, out)
        self.assertIn("1075.00 -> 537.50", out)
        self.assertNotIn(untouched.invoice_number, out)
        inv.refresh_from_db()
        self.assertEqual(inv.amount_due, D("1075"))

        with as_app_role():                      # as production runs it
            self.run_command("--apply")
        inv.refresh_from_db()
        self.assertEqual((inv.amount_due, inv.status), (D("537.50"), "credit"))
        self.assertIn("0 invoice(s)", self.run_command("--apply"))
        self.assert_subledgers_ar(inv)

    def assert_subledgers_ar(self, inv):
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, D("537.50"))     # was right all along
        self.assertEqual(SaleReturn.objects.filter(invoice=inv).count(), 1)

    def test_a_part_paid_invoice_that_nothing_is_left_on_becomes_paid(self):
        inv = self.book("cash", "537.50")
        self.give_back(inv, refund_method="account")
        Invoice.objects.filter(pk=inv.pk).update(amount_due=D("537.50"), status="partially_paid")
        self.run_command("--apply")
        inv.refresh_from_db()
        self.assertEqual((inv.amount_due, inv.status), (D("0"), "paid"))

    def test_apply_writes_one_audit_row_per_changed_invoice_and_dry_run_none(self):
        from apps.core.models import AuditLog
        inv = self.book()
        self.give_back(inv)
        Invoice.objects.filter(pk=inv.pk).update(amount_due=D("1075"))
        def repair_rows():
            return [r for r in AuditLog.objects.filter(object_id=str(inv.pk), model_name="Invoice")
                    if r.changes.get("source") == "repair_return_balances"]
        self.run_command()
        self.assertEqual(repair_rows(), [])
        self.run_command("--apply")
        self.assertEqual(len(repair_rows()), 1)
        c = repair_rows()[0].changes
        self.assertEqual(c["source"], "repair_return_balances")
        self.assertEqual((c["old_amount_due"], c["new_amount_due"]), ("1075.00", "537.50"))
        self.assertEqual(c["new_status"], "credit")
        self.run_command("--apply")                      # nothing left to change: no second row
        self.assertEqual(len(repair_rows()), 1)


class BouncedChequeIsNotMoneyPaidBackTests(ReturnBalanceBase):
    """A bounced cheque is reversed by a negative payment row. That row is not a refund: counting
    it as one cut what a return or void gave back of the money that really arrived."""

    def pay_cheque_and_bounce(self, inv, amount, **extra):
        res = self.api.post(f"{URL}{inv.id}/pay/", {"amount": amount, "method": "cheque", **extra}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        cheque = inv.payments.get(method="cheque", amount__gt=0, cheque_status="undeposited")
        res = self.api.post(f"{CHQ_URL}{cheque.id}/bounce/", {"reason": "no funds"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        inv.refresh_from_db()

    def paid_back(self, inv):
        return -sum(p.amount for p in inv.payments.exclude(cheque_status="bounced").filter(amount__lt=0))

    def test_return_for_cash_gives_back_the_cash_that_was_paid(self):
        inv = self.book("cash", "500")
        self.pay_cheque_and_bounce(inv, "575.00")
        self.give_back(inv, 2, refund_method="cash")
        self.assertEqual(self.paid_back(inv), D("500"))
        self.assert_agrees(inv, "0", "returned")
        self.assert_subledgers_ar()

    def test_return_as_store_credit_keeps_the_cash_that_was_paid(self):
        inv = self.book("cash", "500")
        self.pay_cheque_and_bounce(inv, "575.00")
        self.give_back(inv, 2, refund_method="store_credit")
        self.assertEqual(SaleReturn.objects.get(invoice=inv).store_credit_amount, D("500"))

    def test_tax_on_the_bounced_cheque_is_not_held_back_either(self):
        inv = self.book("cash", "500")
        self.pay_cheque_and_bounce(inv, "575.00", wht_rate_percent="5", wht_amount="25.00")
        self.give_back(inv, 2, refund_method="cash")
        self.assertEqual(self.paid_back(inv), D("500"))

    def test_void_gives_back_a_good_cheque_in_full_beside_a_bounced_one(self):
        inv = self.book()
        res = self.api.post(f"{URL}{inv.id}/pay/", {"amount": "300.00", "method": "cheque"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        good = inv.payments.get()
        SalePayment.objects.filter(pk=good.pk).update(cheque_status="deposited")
        self.pay_cheque_and_bounce(inv, "575.00", wht_rate_percent="5", wht_amount="25.00")
        self.assertEqual(refunds.money_received(inv), D("300"))
        self.assertEqual(refunds.held_by_method(inv), {"cheque": D("300")})

    def assert_subledgers_ar(self):
        self.customer.refresh_from_db()
        self.assertEqual(self.gl("ar"), self.customer.outstanding_balance)


class ReturnsLineOnInvoiceTests(ReturnBalanceBase):
    """After a return the invoice screen/PDF/email show Total, Returns, Paid, Amount due
    and they add up."""

    def test_returns_amount_makes_total_returns_paid_and_due_add_up(self):
        inv = self.book("credit", "300")
        before = self.api.get(f"{URL}{inv.id}/").data
        self.assertEqual(D(before["returns_amount"]), D("0"))
        self.give_back(inv)
        data = self.api.get(f"{URL}{inv.id}/").data
        self.assertEqual(D(data["returns_amount"]), D("537.50"))
        self.assertEqual(D(data["total_amount"]) - D(data["returns_amount"]) - D(data["amount_paid"]),
                         D(data["amount_due"]))  # 1075 - 537.50 - 300 = 237.50

    def test_list_carries_returns_amount_without_a_query_per_invoice(self):
        inv = self.book()
        self.give_back(inv)
        rows = self.api.get(URL).data
        rows = rows["results"] if isinstance(rows, dict) else rows
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(D(by_id[str(inv.id)]["returns_amount"]), D("537.50"))

    def test_cash_refunded_return_shows_no_returns_line(self):
        inv = self.book("cash", "1075")
        self.give_back(inv, 2, refund_method="cash")
        data = self.api.get(f"{URL}{inv.id}/").data
        self.assertEqual(D(data["returns_amount"]), D("0"))
        self.assertEqual(D(data["amount_due"]), D("0"))
