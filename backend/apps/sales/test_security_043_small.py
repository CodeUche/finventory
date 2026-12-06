"""
Security findings F12, F13 and F16 (the smaller hardening items on cash and refunds).

F12: the person who APPROVED a refund cannot also confirm it was paid, unless they are the owner (flagged);
     a bounced-cheque bank charge must be a real number and no bigger than the cheque.
F13: only one open store-credit cash-out per customer, enforced by the database.
F16: NaN / Infinity amounts and non-UUID ids are a clean 400, never a 500.
"""
from datetime import date

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.sales.models import RefundAuditEntry, RefundRequest
from apps.sales.test_new_sale_and_invoice import D, URL, _client
from apps.sales.test_wpa_refunds import PAYOUT_URL, REASON, REQ_URL, WpaBase, member
from apps.sales.test_wpd_cash_handling import CHQ_URL, GW_URL, WHT_URL, CashBase


class RefundConfirmerTests(WpaBase):
    def approved_payout(self, approver_api):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        res = self.approve(req, approver_api)
        self.assertEqual(res.status_code, 200, res.data)
        return inv.refund_payouts.get()

    def done(self, api, payout):
        return api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "TRF-1"}, format="json")

    def test_the_admin_who_approved_cannot_also_confirm_it_was_paid(self):
        admin = member(self.org, "wpa_admin@example.com", "admin")
        admin_api = _client(admin, self.org)
        payout = self.approved_payout(admin_api)
        res = self.done(admin_api, payout)
        self.assertEqual(res.status_code, 403, res.data)
        self.assertIn("someone else", res.data["error"])
        payout.refresh_from_db()
        self.assertEqual(payout.status, "pending")
        self.assertEqual(self.done(self.m_api, payout).status_code, 200)       # a manager can

    def test_the_owner_may_do_both_and_it_is_flagged(self):
        payout = self.approved_payout(self.api)
        self.assertEqual(self.done(self.api, payout).status_code, 200)
        entry = RefundAuditEntry.objects.filter(event="refund_done", organisation=self.org).latest("occurred_at")
        self.assertTrue(entry.self_approved)
        self.assertTrue(entry.details.get("self_confirmed"))


class BounceChargeTests(CashBase):
    def banked_cheque(self, amount="2150.00"):
        inv = self.credit_invoice()
        self.pay_with(inv, amount, method="cheque")
        return inv.payments.get()

    def bounce(self, pay, charge):
        return self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {"reason": "x", "bank_charge": charge}, format="json")

    def test_not_a_number_charges_are_a_400(self):
        pay = self.banked_cheque()
        for bad in ("NaN", "sNaN", "Infinity", "-Infinity", "abc"):
            self.assertEqual(self.bounce(pay, bad).status_code, 400, bad)

    def test_a_charge_bigger_than_the_cheque_is_refused(self):
        pay = self.banked_cheque("100.00")
        res = self.bounce(pay, "100.01")
        self.assertEqual(res.status_code, 422, res.data)
        self.assertEqual(self.bounce(pay, "100.00").status_code, 200)


class OneOpenCashOutTests(WpaBase):
    def make(self, status="pending"):
        return RefundRequest.objects.create(
            organisation=self.org, kind="credit_cash_out", status=status, customer=self.customer,
            document_number="C1", amount=D("10"), reason_code="other", expires_at=timezone.now() + timezone.timedelta(days=7))

    def test_the_database_refuses_a_second_open_cash_out_for_one_customer(self):
        self.make()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make()

    def test_a_decided_or_expired_one_does_not_block_a_new_one(self):
        self.make(status="rejected")
        self.make(status="expired")
        self.make()

    def test_an_expired_but_unmarked_request_does_not_stop_a_new_ask(self):
        from apps.sales import refunds
        old = self.make()
        RefundRequest.objects.filter(pk=old.pk).update(expires_at=timezone.now() - timezone.timedelta(hours=1))
        from apps.customers import store_credit as sc
        self.customer.refresh_from_db()
        sc.topup(self.org, self.customer, D("100"), "cash", actor=self.user)
        out = refunds.submit_credit_cash_out(self.customer, self.cashier, D("10"), "cash", "other", "customer asked for it today")
        self.assertEqual(out["outcome"], "requested")
        old.refresh_from_db()
        self.assertEqual(old.status, "expired")


class BadNumbersAndIds(CashBase):
    def test_not_a_number_amounts_in_the_withholding_proposal_are_a_400(self):
        inv = self.credit_invoice()
        for bad in ("NaN", "Infinity", "-Infinity"):
            res = self.api.get(f"{WHT_URL}proposal/", {"invoice": str(inv.id), "amount": bad, "rate_percent": "10"})
            self.assertEqual(res.status_code, 400, bad)
        res = self.api.get(f"{WHT_URL}proposal/", {"invoice": "not-a-uuid", "amount": "10", "rate_percent": "10"})
        self.assertEqual(res.status_code, 400)

    def test_gateway_settlement_amounts_must_be_real_numbers(self):
        for bad in ("NaN", "Infinity"):
            res = self.api.post(GW_URL, {"payment_ids": [], "net_amount": bad}, format="json")
            self.assertEqual(res.status_code, 400, bad)
            res = self.api.post(GW_URL, {"payment_ids": [], "net_amount": "10", "fee_amount": bad}, format="json")
            self.assertEqual(res.status_code, 400, bad)

    def test_a_bad_invoice_id_in_the_refund_lists_is_a_400(self):
        self.assertEqual(self.api.get(REQ_URL, {"invoice": "nope"}).status_code, 400)
        self.assertEqual(self.api.get(PAYOUT_URL, {"invoice": "nope"}).status_code, 400)
        self.assertEqual(self.api.get(REQ_URL).status_code, 200)
