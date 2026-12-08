"""
"The way they paid" on a credit invoice that was paid later by card / gateway / bank: the return gives the money back
the way it came in (through the existing refund machinery), not as account credit that leaves it in Gateway clearing.
"""
from django.utils import timezone

from apps.sales.models import RefundPayout
from apps.sales.test_new_sale_and_invoice import D, URL
from apps.sales.test_wpd_cash_handling import CashBase, Z


class ReturnDefaultFollowsTheMoney(CashBase):
    def paid_by_card(self, amount="2150"):
        from apps.sales.services import SaleService
        inv = self.credit_invoice()                       # 2,150 = 2 x 1,000 + VAT
        SaleService.record_payment_from_gateway(
            invoice=inv, amount=D(amount), reference="PSK-R", channel="card", provider="paystack")
        inv.refresh_from_db()
        return inv

    def give_back(self, inv, qty="2", client=None, **extra):
        return (client or self.api).post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(inv.items.get().id), "quantity_returned": qty}], **extra}, format="json")

    def test_a_card_paid_credit_invoice_defaults_to_a_refund_pending_at_the_provider(self):
        inv = self.paid_by_card()
        res = self.give_back(inv)
        self.assertEqual(res.status_code, 201, res.data)
        payout = RefundPayout.objects.get(invoice=inv)
        self.assertEqual((payout.amount, payout.status), (D("2150"), RefundPayout.Status.PENDING))
        self.assertTrue(payout.source_payment.via_gateway)
        inv.customer.refresh_from_db()
        self.assertEqual(inv.customer.outstanding_balance, Z)      # not parked as account credit as well
        self.assert_all_balanced()

    def test_account_credit_and_store_credit_can_still_be_chosen(self):
        inv = self.paid_by_card()
        self.assertEqual(self.give_back(inv, qty="1", refund_method="account").status_code, 201)
        self.assertEqual(self.give_back(inv, qty="1", refund_method="store_credit").status_code, 201)
        self.assertFalse(RefundPayout.objects.filter(invoice=inv).exists())

    def test_a_cashier_is_still_told_to_ask_a_manager_and_may_credit_the_account(self):
        inv = self.paid_by_card()
        cashier = self.staff_client("staff")
        res = self.give_back(inv, client=cashier)
        self.assertEqual((res.status_code, res.data["error"]), (403, "Ask a manager to approve this refund."))
        self.assertEqual(self.give_back(inv, client=cashier, refund_method="account").status_code, 201)

    def test_while_money_is_still_owed_the_return_comes_off_the_debt_first(self):
        inv = self.paid_by_card("1500")                    # 650 still owed
        res = self.give_back(inv)                          # 2,150 of goods back
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(RefundPayout.objects.get(invoice=inv).amount, D("1500"))
        inv.customer.refresh_from_db()
        self.assertEqual(inv.customer.outstanding_balance, Z)

    def test_a_small_return_against_a_debt_pays_nothing_out(self):
        inv = self.paid_by_card("500")                     # 1,650 still owed
        self.assertEqual(self.give_back(inv, qty="1").status_code, 201)
        self.assertFalse(RefundPayout.objects.filter(invoice=inv).exists())

    def test_a_transfer_into_the_bank_waits_to_be_confirmed_and_is_then_paid_from_the_bank(self):
        inv = self.credit_invoice()
        self.assertEqual(self.pay_with(inv, "2150").status_code, 201)
        res = self.give_back(inv)
        self.assertEqual(res.status_code, 201, res.data)
        payout = RefundPayout.objects.get(invoice=inv)
        self.assertEqual((payout.method, payout.status), ("bank_transfer", RefundPayout.Status.PENDING))
        self.assertEqual(self.gl("bank"), D("2150"))                    # not paid out until somebody confirms
        from apps.sales import refunds
        refunds.mark_refund_done(payout.id, self.user, self.org, timezone.localdate(), "TRF-1")
        self.assertEqual(self.gl("bank"), Z)
        self.assert_all_balanced()

    def test_cash_on_a_credit_invoice_stays_as_it_was(self):
        inv = self.credit_invoice()
        self.assertEqual(self.pay_with(inv, "2150", method="cash").status_code, 201)
        self.assertEqual(self.give_back(inv).status_code, 201)
        inv.refresh_from_db()
        self.assertFalse(inv.payments.filter(amount__lt=0).exists())

    def test_another_organisation_cannot_return_it(self):
        inv = self.paid_by_card()
        res = self.give_back(inv, client=self.other_org_client()[0])
        self.assertIn(res.status_code, (403, 404))
