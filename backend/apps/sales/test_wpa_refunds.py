"""
WP-A, customer money: void / refund approval, refund states and account 2060, partial deposit
refund. The accountant's worked examples are tests, written as the ruling gives them.

Account roles are read through the organisation's own mapping (never a hard-coded code).
Amounts are exact Decimals. VAT 7.5%.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone

from apps.accounting.foundation_accounts import customer_refunds_payable_account, wht_receivable_account
from apps.accounting.models import JournalEntry, JournalLine
from apps.customers.models import Customer
from apps.notifications.models import Notification
from apps.sales import refunds
from apps.sales.models import Invoice, RefundAuditEntry, RefundPayout, RefundRequest, SalePayment
from apps.sales.test_new_sale_and_invoice import D, URL, _client, _user
from apps.sales.test_sales_ledger import LedgerBase
from apps.tenancy.models import Membership, ModulePermission
from apps.tenancy.services import OrganisationService

REASON = {"reason_code": "customer_cancelled", "reason_note": "Customer changed their mind"}
REQ_URL = "/api/v1/sales/refund-requests/"
PAYOUT_URL = "/api/v1/sales/refund-payouts/"


def member(org, email, role, sales="edit", customers="edit"):
    user = _user(email)
    m = Membership.objects.create(organisation=org, user=user, role=role)
    for module, level in (("sales", sales), ("customers", customers)):
        if level:
            ModulePermission.objects.create(membership=m, module=module, access_level=level)
    return user


class WpaBase(LedgerBase):
    """Owner (self.user), a manager, a second manager, a cashier (staff with edit Sales) and a viewer."""

    def setUp(self):
        super().setUp()
        # notifications go out on commit; a TestCase never commits, so run them at once
        on_commit = patch("apps.notifications.services.transaction.on_commit", side_effect=lambda fn: fn())
        on_commit.start()
        self.addCleanup(on_commit.stop)
        self.manager = member(self.org, "wpa_manager@example.com", "manager")
        self.manager2 = member(self.org, "wpa_manager2@example.com", "manager")
        self.cashier = member(self.org, "wpa_cashier@example.com", "staff")
        self.viewer = member(self.org, "wpa_viewer@example.com", "viewer", sales="view", customers="view")
        self.m_api = _client(self.manager, self.org)
        self.m2_api = _client(self.manager2, self.org)
        self.c_api = _client(self.cashier, self.org)
        self.v_api = _client(self.viewer, self.org)

    # ── books ───────────────────────────────────────────────────────────────
    def payable(self):
        return customer_refunds_payable_account(self.org)

    def net(self, account, credit_positive=False):
        rows = JournalLine.objects.filter(account=account, journal_entry__organisation=self.org,
                                          journal_entry__status="posted")
        n = sum((r.debit - r.credit for r in rows), D("0"))
        return -n if credit_positive else n

    def p2060(self):
        """What the business owes customers back (credit balance of 2060)."""
        return self.net(self.payable(), credit_positive=True)

    def lines_by_account(self, entry):
        out = {}
        for ln in entry.lines.select_related("account"):
            d, c = out.get(ln.account_id, (D("0"), D("0")))
            out[ln.account_id] = (d + ln.debit, c + ln.credit)
        return out

    def dr_cr(self, entry, account):
        return self.lines_by_account(entry).get(account.id, (D("0"), D("0")))

    # ── invoices ────────────────────────────────────────────────────────────
    def deferred_1075(self, paid="500.00", method="cash", **over):
        """The ruling's example: an invoice of 1,075 (1,000 + 75 VAT), the customer paid 500 in
        advance, nothing delivered yet."""
        body = {"items": [self.line(qty=1)], "amount_paid": paid, "defer_fulfillment": True,
                "payment_method": method}
        body.update(over)
        return self.ok(**body)

    def void(self, inv, api=None, body=None):
        return (api or self.api).post(f"{URL}{inv.id}/void/", REASON if body is None else body, format="json")

    def pending(self, inv):
        return RefundRequest.objects.filter(invoice=inv, status="pending").first()

    def approve(self, req, api=None):
        return (api or self.m_api).post(f"{REQ_URL}{req.id}/approve/", {}, format="json")


# ═════════════════════════════════════════════════════════════════════════════
class AccountantWorkedExamples(WpaBase):
    """ruling-accountant.md, section 1: VOID AND REFUND."""

    def test_example_cash_refund_invoice_1075_customer_paid_500_manager_approves(self):
        inv = self.deferred_1075("500.00", "cash")
        self.assertEqual((inv.total_amount, inv.tax_amount, inv.amount_paid), (D("1075"), D("75"), D("500")))
        res = self.void(inv, self.c_api)                       # the cashier can only ask
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(self.api.get(f"{URL}{inv.id}/").data["pending_refund_request"]["kind"], "void")
        inv.refresh_from_db()
        self.assertNotEqual(inv.status, "voided")              # nothing posted until approved
        self.assertEqual(self.p2060(), D("0"))
        res = self.approve(self.pending(inv))
        self.assertEqual(res.status_code, 200, res.data)
        inv.refresh_from_db()
        self.assertEqual(inv.status, "voided")
        # At void: money received leaves 2050 and is owed back in 2060 (the mirror entry) ...
        void = JournalEntry.objects.get(organisation=self.org, source_type="invoice_void", source_ref=str(inv.id))
        self.assertEqual(self.dr_cr(void, self.payable()), (D("0"), D("500")))          # CR 2060 500
        self.assertEqual(self.dr_cr(void, self.acct("deposits"))[0], D("1000"))        # the held sale leaves 2050
        self.assertEqual(self.dr_cr(void, self.acct("cash")), (D("0"), D("0")))        # never credited to Cash here
        # ... cash refund paid: DR 2060 500, CR Cash 500
        paid = JournalEntry.objects.get(organisation=self.org, source_type="refund_payout")
        self.assertEqual(self.dr_cr(paid, self.payable()), (D("500"), D("0")))
        self.assertEqual(self.dr_cr(paid, self.acct("cash")), (D("0"), D("500")))
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.gl("cash"), D("0"))
        self.assertEqual(self.gl("deposits"), D("0"))
        self.assertEqual(self.gl("ar"), D("0"))
        self.assert_all_balanced()

    def test_example_gateway_refund_stays_pending_until_the_provider_confirms(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.assertEqual(self.void(inv, self.api).status_code, 200)    # owner: self-approved
        inv.refresh_from_db()
        self.assertEqual(inv.status, "voided")
        # the void posts only the first entry: the money is owed (2060) and still sits in the bank
        self.assertEqual(self.p2060(), D("500"))
        self.assertEqual(self.gl("bank"), D("500"))
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="refund_payout").exists())
        payout = inv.refund_payouts.get()
        self.assertEqual((payout.status, payout.amount), ("pending", D("500")))
        data = self.api.get(f"{URL}{inv.id}/").data
        self.assertEqual(data["refund_status"], "pending_provider")            # never "Refunded" yet
        self.assertEqual(data["refund_payouts"][0]["status_label"],
                         "Refund not paid yet: pay it back by transfer, then mark it done")
        # on provider confirmation: DR 2060 500, CR Bank 500, status Refunded
        res = self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                              {"done_on": date.today().isoformat(), "provider_reference": "PSK-998877"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        e = JournalEntry.objects.get(organisation=self.org, source_type="refund_payout", source_ref=str(payout.id))
        self.assertEqual(self.dr_cr(e, self.payable()), (D("500"), D("0")))
        self.assertEqual(self.dr_cr(e, self.acct("bank")), (D("0"), D("500")))
        payout.refresh_from_db()
        self.assertEqual((payout.status, payout.provider_reference, payout.done_on),
                         ("refunded", "PSK-998877", date.today()))
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.gl("bank"), D("0"))
        self.assertEqual(self.api.get(f"{URL}{inv.id}/").data["refund_status"], "refunded")

    def test_example_refund_failed_keeps_the_liability_and_alerts_the_managers(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        res = self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_failed/", {"note": "Paystack rejected the refund"},
                              format="json")
        self.assertEqual(res.status_code, 200, res.data)
        payout.refresh_from_db()
        self.assertEqual(payout.status, "failed")
        self.assertEqual(self.p2060(), D("500"))                               # liability stays in 2060
        self.assertEqual(self.api.get(f"{URL}{inv.id}/").data["refund_status"], "failed")
        self.assertTrue(Notification.objects.filter(
            organisation=self.org, recipient=self.user, title__startswith="Refund failed").exists())
        # a failed refund can still be confirmed once it is paid another way
        res = self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                              {"done_on": date.today().isoformat(), "provider_reference": "TRF-2"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.p2060(), D("0"))

    def wht_invoice(self):
        """A 500 invoice (no VAT), nothing delivered; the customer pays it keeping 10% tax: cash 450."""
        inv = self.ok(items=[self.line(self.service, 1, "500")], payment_method="credit",
                      amount_paid="0", defer_fulfillment=True)
        self.assertEqual(inv.total_amount, D("500"))
        res = self.api.post(f"{URL}{inv.id}/pay/",
                            {"amount": "500", "method": "bank_transfer", "wht_rate_percent": "10"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        inv.refresh_from_db()
        return inv

    def test_example_wht_on_void_gross_500_wht_50_cash_450(self):
        """DR 2050 500, CR 1470 WHT receivable 50, CR 2060 450. Refund only the cash received."""
        inv = self.wht_invoice()
        self.assertEqual(self.net(wht_receivable_account(self.org)), D("50"))
        res = self.void(inv, self.api, {"reason_code": "customer_cancelled",
                                        "reason_note": "Customer cancelled, WHT certificate to follow"})
        self.assertEqual(res.status_code, 200, res.data)
        void = JournalEntry.objects.get(organisation=self.org, source_type="invoice_void", source_ref=str(inv.id))
        self.assertEqual(self.dr_cr(void, self.acct("deposits")), (D("500"), D("0")))             # DR 2050 500
        self.assertEqual(self.dr_cr(void, wht_receivable_account(self.org)), (D("0"), D("50")))   # CR 1470 50
        self.assertEqual(self.dr_cr(void, self.payable()), (D("0"), D("450")))                    # CR 2060 450
        self.assertEqual(self.dr_cr(void, self.acct("bank")), (D("0"), D("0")))
        payout = inv.refund_payouts.get()
        self.assertEqual(payout.amount, D("450"))                                                  # only the cash received
        self.assertEqual(SalePayment.objects.get(invoice=inv, amount__lt=0).amount, D("-450"))
        self.assertEqual(self.net(wht_receivable_account(self.org)), D("0"))
        from apps.sales.cash_models import SaleWithholding
        self.assertEqual([w.status for w in SaleWithholding.objects.filter(invoice=inv)], ["reversed"])
        self.assert_all_balanced()

    def test_a_deposit_refund_never_hands_back_the_tax_the_customer_withheld(self):
        inv = self.wht_invoice()
        info = self.api.get(f"{URL}{inv.id}/refund_info/").data
        self.assertEqual((info["cap"], info["money_received"], info["held_by_method"]),
                         ("450.00", "450.00", {"bank_transfer": "450.00"}))
        over = self.api.post(f"{URL}{inv.id}/refund_deposit/",
                             {"amount": "450.01", "method": "bank_transfer", **REASON}, format="json")
        self.assertEqual(over.status_code, 422)


# ═════════════════════════════════════════════════════════════════════════════
class VoidApprovalRules(WpaBase):
    def test_a_reason_is_always_required_even_for_an_unpaid_invoice(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        for body in ({}, {"reason_code": ""}, {"reason_code": "nonsense"}):
            self.assertEqual(self.void(inv, self.api, body).status_code, 400, body)
        inv.refresh_from_db()
        self.assertNotEqual(inv.status, "voided")

    def test_other_needs_a_note_and_money_taken_needs_ten_characters(self):
        unpaid = self.sale(payment_method="credit", amount_paid="0")
        self.assertEqual(self.void(unpaid, self.api, {"reason_code": "other"}).status_code, 400)
        paid = self.deferred_1075("500.00")
        res = self.void(paid, self.api, {"reason_code": "customer_cancelled", "reason_note": "too short"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("at least 10", res.data["error"])
        paid.refresh_from_db()
        self.assertNotEqual(paid.status, "voided")

    def test_voiding_an_unpaid_invoice_needs_only_the_reason_and_no_approval(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        res = self.void(inv, self.c_api, {"reason_code": "duplicate_sale"})        # cashier, no note needed
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["outcome"], "voided")
        inv.refresh_from_db()
        self.assertEqual(inv.status, "voided")
        self.assertFalse(RefundRequest.objects.filter(invoice=inv).exists())
        e = RefundAuditEntry.objects.get(invoice=inv, event="executed")
        self.assertEqual((e.reason_code, e.actor_email, e.old_status, e.new_status),
                         ("duplicate_sale", self.cashier.email, "credit", "voided"))

    def test_cashier_request_posts_nothing_and_notifies_the_managers(self):
        inv = self.deferred_1075("500.00", "cash")
        entries = JournalEntry.objects.filter(organisation=self.org).count()
        res = self.void(inv, self.c_api)
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(res.data["outcome"], "requested")
        inv.refresh_from_db()
        self.assertEqual(inv.status, "partially_paid")                            # as it was
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), entries)
        self.assertEqual(SalePayment.objects.filter(invoice=inv, amount__lt=0).count(), 0)
        for person in (self.manager, self.manager2, self.user):
            self.assertTrue(Notification.objects.filter(
                organisation=self.org, recipient=person, category="sales",
                title__startswith="Approval needed").exists(), person.email)
        self.assertFalse(Notification.objects.filter(recipient=self.cashier, title__startswith="Approval").exists())
        req = self.pending(inv)
        self.assertEqual((req.requested_by_id, req.amount, req.reason_code), (self.cashier.id, D("500"), "customer_cancelled"))
        self.assertTrue(RefundAuditEntry.objects.filter(request=req, event="requested").exists())

    def test_a_paid_delivered_invoice_still_needs_a_return_not_a_void(self):
        inv = self.sale(amount_paid="2150.00")
        res = self.void(inv, self.api)
        self.assertEqual(res.status_code, 422)
        self.assertIn("return", res.data["error"].lower())

    def test_approval_is_always_needed_when_money_was_received_whatever_the_amount(self):
        inv = self.deferred_1075("1.00", "cash")                                   # NGN 1: no threshold
        res = self.void(inv, self.c_api)
        self.assertEqual(res.status_code, 202)

    def test_manager_approves_void_posts_notifies_requester_and_fills_the_audit_record(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        res = self.approve(req)
        self.assertEqual(res.status_code, 200, res.data)
        req.refresh_from_db()
        self.assertEqual((req.status, req.decided_by_id, req.self_approved), ("approved", self.manager.id, False))
        self.assertTrue(Notification.objects.filter(
            organisation=self.org, recipient=self.cashier, title__startswith="Approved").exists())
        events = list(RefundAuditEntry.objects.filter(invoice=inv).values_list("event", flat=True))
        self.assertEqual(events, ["requested", "approved", "refund_paid", "executed"])
        ex = RefundAuditEntry.objects.get(invoice=inv, event="executed")
        self.assertEqual(ex.requested_by_email, self.cashier.email)
        self.assertEqual(ex.actor_email, self.manager.email)
        self.assertEqual((ex.reason_code, ex.reason_note, ex.document_number, ex.amount),
                         ("customer_cancelled", "Customer changed their mind", inv.invoice_number, D("500")))
        self.assertEqual(ex.details["refund_by_method"], {"cash": "500.0000"})
        self.assertEqual(self.on_hand(self.taxed), D("100"))

    def test_reject_leaves_the_invoice_unchanged_stores_the_reason_and_tells_the_requester(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        bad = self.m_api.post(f"{REQ_URL}{req.id}/reject/", {}, format="json")
        self.assertEqual(bad.status_code, 400)
        res = self.m_api.post(f"{REQ_URL}{req.id}/reject/", {"note": "Customer already collected goods"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        req.refresh_from_db()
        inv.refresh_from_db()
        self.assertEqual((req.status, req.decision_note), ("rejected", "Customer already collected goods"))
        self.assertNotEqual(inv.status, "voided")
        self.assertTrue(Notification.objects.filter(recipient=self.cashier, title__startswith="Rejected").exists())
        self.assertIsNone(self.pending(inv))
        # edits are possible again
        self.assertEqual(self.c_api.post(f"{URL}{inv.id}/pay/", {"amount": "100", "method": "cash"}, format="json").status_code, 201)

    def test_requester_cannot_approve_their_own_request_only_the_owner_can(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.void(inv, self.m_api)                                           # a manager asks
        self.assertEqual(res.status_code, 202)
        req = self.pending(inv)
        res = self.approve(req, self.m_api)
        self.assertEqual(res.status_code, 403, res.data)                           # not their own
        self.assertIn("someone else", res.data["error"])
        self.assertEqual(self.approve(req, self.m2_api).status_code, 200)          # a second manager can

    def test_cashier_cannot_approve_their_own_request_or_see_anyone_elses(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        self.assertEqual(self.approve(self.pending(inv), self.c_api).status_code, 403)
        other = self.deferred_1075("500.00", "cash")
        self.void(other, self.m_api)
        self.assertEqual(self.approve(self.pending(other), self.c_api).status_code, 404)
        self.assertEqual(self.pending(other).status, "pending")

    def test_owner_approves_their_own_void_at_once_and_it_is_flagged_self_approved(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.void(inv, self.api)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["outcome"], "voided")
        req = RefundRequest.objects.get(invoice=inv)
        self.assertEqual((req.status, req.self_approved, req.requested_by_id, req.decided_by_id),
                         ("approved", True, self.user.id, self.user.id))
        self.assertTrue(RefundAuditEntry.objects.filter(invoice=inv, event="approved", self_approved=True).exists())
        self.assertTrue(RefundAuditEntry.objects.filter(invoice=inv, event="executed", self_approved=True).exists())

    def test_admin_may_self_approve_only_when_nobody_else_could(self):
        admin = member(self.org, "wpa_admin@example.com", "admin")
        self.assertFalse(refunds.may_self_approve(admin, self.org))                # an owner and managers exist
        self.assertFalse(refunds.may_self_approve(self.manager, self.org))
        self.assertTrue(refunds.may_self_approve(self.user, self.org))
        Membership.objects.filter(organisation=self.org).exclude(user=admin).update(is_active=False)
        self.assertTrue(refunds.may_self_approve(admin, self.org))                 # a one-person business

    def test_double_approve_posts_only_one_void(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        self.assertEqual(self.approve(req, self.m_api).status_code, 200)
        second = self.approve(req, self.m2_api)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="invoice_void").count(), 1)
        self.assertEqual(RefundPayout.objects.filter(invoice=inv).count(), 1)

    def test_double_click_on_void_makes_one_request(self):
        inv = self.deferred_1075("500.00", "cash")
        self.assertEqual(self.void(inv, self.c_api).status_code, 202)
        again = self.void(inv, self.c_api)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(RefundRequest.objects.filter(invoice=inv).count(), 1)

    def test_a_request_expires_after_seven_days_and_the_invoice_is_normal_again(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        self.assertGreater(req.expires_at - timezone.now(), timedelta(days=6, hours=23))
        RefundRequest.objects.filter(pk=req.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        res = self.approve(req)
        self.assertEqual(res.status_code, 409)
        req.refresh_from_db()
        self.assertEqual(req.status, "expired")
        self.assertTrue(RefundAuditEntry.objects.filter(request=req, event="expired").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.cashier, title__startswith="Request expired").exists())
        self.assertEqual(self.c_api.post(f"{URL}{inv.id}/pay/", {"amount": "100", "method": "cash"}, format="json").status_code, 201)

    def test_the_daily_task_expires_stale_requests(self):
        from apps.sales.tasks import expire_refund_requests
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        RefundRequest.objects.filter(invoice=inv).update(expires_at=timezone.now() - timedelta(hours=1))
        expire_refund_requests.apply()
        self.assertEqual(RefundRequest.objects.get(invoice=inv).status, "expired")

    def test_the_requester_can_withdraw_their_request(self):
        inv = self.deferred_1075("500.00", "cash")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        res = self.c_api.post(f"{REQ_URL}{req.id}/reject/", {"note": "Asked by mistake"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(RefundRequest.objects.get(pk=req.pk).status, "cancelled")

    def test_void_preview_says_what_will_happen(self):
        inv = self.deferred_1075("500.00", "cash")
        data = self.c_api.get(f"{URL}{inv.id}/void_preview/").data
        self.assertEqual((data["money_received"], data["needs_approval"], data["refund_by_method"]),
                         ("500.00", True, {"cash": "500.00"}))


class PendingRequestBlocks(WpaBase):
    def setUp(self):
        super().setUp()
        self.inv = self.deferred_1075("500.00", "cash")
        self.assertEqual(self.void(self.inv, self.c_api).status_code, 202)
        self.item = self.inv.items.first()

    def refused(self, res):
        self.assertEqual(res.status_code, 422, getattr(res, "data", None))
        self.assertIn("waiting for approval", res.data["error"])

    def test_edits_are_blocked(self):
        res = self.api.patch(f"{URL}{self.inv.id}/edit_lines/", {
            "items": [{"product_id": str(self.taxed.id), "quantity": 2, "unit_price": "1000"}]}, format="json")
        self.refused(res)
        self.refused(self.api.patch(f"{URL}{self.inv.id}/", {"due_date": "2099-01-01"}, format="json"))

    def test_staff_payments_are_blocked(self):
        self.refused(self.api.post(f"{URL}{self.inv.id}/pay/", {"amount": "100", "method": "cash"}, format="json"))
        self.refused(self.api.post(f"{URL}{self.inv.id}/pay_split/", {"tenders": [{"amount": "100", "method": "cash"}]}, format="json"))

    def test_returns_and_delivery_are_blocked(self):
        res = self.api.post(f"{URL}{self.inv.id}/process_return/", {
            "items": [{"sale_item_id": str(self.item.id), "quantity_returned": "1"}]}, format="json")
        self.refused(res)
        self.refused(self.api.post(f"{URL}{self.inv.id}/fulfill/"))

    def test_money_from_the_payment_provider_is_still_recorded(self):
        from apps.sales.services import SaleService
        p = SaleService.record_payment_from_gateway(self.inv, D("100"), "PSK-1", channel="card")
        self.assertEqual(p.amount, D("100"))                                       # a webhook is real money


class RefundPermissionsAndTenancy(WpaBase):
    def setUp(self):
        super().setUp()
        self.other_owner = _user("wpa_other_owner@example.com")
        self.other_org = OrganisationService.create_organisation(
            name="Other Org", owner=self.other_owner, extra={"currency": "NGN", "country": "NG"})
        self.o_api = _client(self.other_owner, self.other_org)

    def test_a_viewer_cannot_void(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        self.assertEqual(self.void(inv, self.v_api).status_code, 403)

    def test_staff_without_edit_access_to_sales_cannot_void(self):
        lowly = member(self.org, "wpa_lowly@example.com", "staff", sales="write")
        inv = self.sale(payment_method="credit", amount_paid="0")
        self.assertEqual(self.void(inv, _client(lowly, self.org)).status_code, 403)

    def test_another_organisation_gets_404_on_every_new_endpoint(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.c_api)
        req = self.pending(inv)
        for method, url, body in (
            ("post", f"{URL}{inv.id}/void/", REASON),
            ("get", f"{URL}{inv.id}/void_preview/", None),
            ("get", f"{URL}{inv.id}/refund_info/", None),
            ("get", f"{URL}{inv.id}/refund_audit/", None),
            ("post", f"{URL}{inv.id}/refund_deposit/", {"amount": "10", "method": "bank_transfer", **REASON}),
            ("get", f"{REQ_URL}{req.id}/", None),
            ("post", f"{REQ_URL}{req.id}/approve/", {}),
            ("post", f"{REQ_URL}{req.id}/reject/", {"note": "no"}),
        ):
            res = getattr(self.o_api, method)(url, body, format="json") if body is not None else getattr(self.o_api, method)(url)
            self.assertEqual(res.status_code, 404, f"{method} {url}: {res.status_code}")
        listing = self.o_api.get(REQ_URL).data
        rows = listing["results"] if isinstance(listing, dict) and "results" in listing else listing
        self.assertEqual(len(rows), 0)
        self.assertEqual(RefundRequest.objects.get(pk=req.pk).status, "pending")

    def test_payouts_of_another_organisation_are_invisible_and_cannot_be_confirmed(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        body = {"done_on": date.today().isoformat(), "provider_reference": "X-1"}
        self.assertEqual(self.o_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/", body, format="json").status_code, 404)
        self.assertEqual(self.o_api.post(f"{PAYOUT_URL}{payout.id}/mark_failed/", {"note": "no"}, format="json").status_code, 404)
        self.assertEqual(self.o_api.get(f"{PAYOUT_URL}{payout.id}/").status_code, 404)
        self.assertEqual(self.o_api.get(f"{PAYOUT_URL}summary/").data["pending"], 0)
        self.assertEqual(RefundPayout.objects.get(pk=payout.pk).status, "pending")

    def test_a_cashier_cannot_confirm_a_refund_and_sees_only_their_own_requests(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        body = {"done_on": date.today().isoformat(), "provider_reference": "X-1"}
        self.assertEqual(self.c_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/", body, format="json").status_code, 403)
        self.assertEqual(self.c_api.post(f"{PAYOUT_URL}{payout.id}/mark_failed/", {"note": "no"}, format="json").status_code, 403)
        inv2 = self.deferred_1075("500.00", "cash")
        self.void(inv2, self.m_api)                                                # someone else's request
        listing = self.c_api.get(REQ_URL).data
        rows = listing["results"] if isinstance(listing, dict) and "results" in listing else listing
        self.assertEqual(len(rows), 0)

    def test_mark_done_needs_a_reference_and_a_real_date(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        url = f"{PAYOUT_URL}{payout.id}/mark_done/"
        self.assertEqual(self.m_api.post(url, {"done_on": date.today().isoformat()}, format="json").status_code, 400)
        self.assertEqual(self.m_api.post(url, {"provider_reference": "A"}, format="json").status_code, 400)
        future = (date.today() + timedelta(days=3)).isoformat()
        self.assertEqual(self.m_api.post(url, {"done_on": future, "provider_reference": "A"}, format="json").status_code, 400)
        self.assertEqual(RefundPayout.objects.get(pk=payout.pk).status, "pending")

    def test_a_done_refund_cannot_be_confirmed_twice(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        body = {"done_on": date.today().isoformat(), "provider_reference": "A-1"}
        self.assertEqual(self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/", body, format="json").status_code, 200)
        self.assertEqual(self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/", {**body, "provider_reference": "A-2"}, format="json").status_code, 409)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="refund_payout").count(), 1)

    def test_list_filter_and_dashboard_count_for_refunds_pending_at_the_provider(self):
        pending = self.deferred_1075("500.00", "bank_transfer")
        self.void(pending, self.api)
        plain = self.deferred_1075("500.00", "cash")
        self.void(plain, self.api)
        listing = self.api.get(f"{URL}?refund_pending=true").data
        rows = listing["results"] if isinstance(listing, dict) and "results" in listing else listing
        self.assertEqual([r["id"] for r in rows], [str(pending.id)])
        summary = self.api.get(f"{PAYOUT_URL}summary/").data
        self.assertEqual((summary["pending"], summary["pending_amount"]), (1, "500.00"))
        opened = self.api.get(f"{PAYOUT_URL}?status=open").data
        self.assertEqual(len(opened["results"] if isinstance(opened, dict) and "results" in opened else opened), 1)

    def test_the_audit_record_cannot_be_changed_or_deleted(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        self.void(inv, self.api, {"reason_code": "duplicate_sale"})
        entry = RefundAuditEntry.objects.filter(invoice=inv).first()
        entry.reason_note = "tampered"
        with self.assertRaises(PermissionError):
            entry.save()
        with self.assertRaises(PermissionError):
            entry.delete()
        with self.assertRaises(PermissionError):
            entry.hard_delete()
        data = self.api.get(f"{URL}{inv.id}/refund_audit/").data
        self.assertEqual([e["event"] for e in data], ["executed"])


# ═════════════════════════════════════════════════════════════════════════════
class PartialDepositRefund(WpaBase):
    """Item 7: money back without a void, using the same approval rule. Capped at money received
    minus value delivered; no revenue effect."""

    def body(self, amount, method="cash", **over):
        return {"amount": amount, "method": method, **REASON, **over}

    def test_cash_deposit_refund_owner_self_approves(self):
        inv = self.deferred_1075("500.00", "cash")
        info = self.api.get(f"{URL}{inv.id}/refund_info/").data
        self.assertEqual((info["cap"], info["money_received"], info["value_delivered"]), ("500.00", "500.00", "0.00"))
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("200.00"), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["outcome"], "refunded")
        inv.refresh_from_db()
        self.assertEqual((inv.amount_paid, inv.amount_due, inv.status), (D("300"), D("775"), "partially_paid"))
        e = JournalEntry.objects.get(organisation=self.org, source_type="deposit_refund")
        self.assertEqual(self.dr_cr(e, self.acct("ar")), (D("200"), D("0")))                 # the customer owes it again
        self.assertEqual(self.dr_cr(e, self.payable()), (D("0"), D("200")))
        paid = JournalEntry.objects.get(organisation=self.org, source_type="refund_payout")
        self.assertEqual(self.dr_cr(paid, self.payable()), (D("200"), D("0")))
        self.assertEqual(self.dr_cr(paid, self.acct("cash")), (D("0"), D("200")))
        self.assertEqual(self.gl("cash"), D("300"))
        self.assertEqual(self.p2060(), D("0"))
        # no revenue / VAT / deposits effect from the refund itself
        self.assertEqual(self.dr_cr(e, self.acct("revenue")), (D("0"), D("0")))
        self.assertEqual(self.dr_cr(e, self.acct("vat")), (D("0"), D("0")))
        self.assertEqual(self.dr_cr(e, self.acct("deposits")), (D("0"), D("0")))
        self.customer.refresh_from_db()
        self.assertEqual(self.gl("ar"), self.customer.outstanding_balance)                   # sub-ledger agrees
        self.assert_all_balanced()

    def test_card_deposit_refund_waits_at_the_provider(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("500.00", "bank_transfer"), format="json").status_code, 200)
        payout = inv.refund_payouts.get()
        self.assertEqual(payout.status, "pending")
        self.assertEqual(self.p2060(), D("500"))
        inv.refresh_from_db()
        self.assertEqual((inv.amount_paid, inv.status), (D("0"), "confirmed"))

    def test_approval_is_always_needed_for_a_cashier(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.c_api.post(f"{URL}{inv.id}/refund_deposit/", self.body("50.00"), format="json")
        self.assertEqual(res.status_code, 202, res.data)
        inv.refresh_from_db()
        self.assertEqual(inv.amount_paid, D("500"))
        req = self.pending(inv)
        self.assertEqual((req.kind, req.amount), ("deposit_refund", D("50")))
        self.assertEqual(self.approve(req).status_code, 200)
        inv.refresh_from_db()
        self.assertEqual(inv.amount_paid, D("450"))
        # while it was pending the invoice was locked
        inv2 = self.deferred_1075("500.00", "cash")
        self.c_api.post(f"{URL}{inv2.id}/refund_deposit/", self.body("50.00"), format="json")
        self.assertEqual(self.api.post(f"{URL}{inv2.id}/pay/", {"amount": "10", "method": "cash"}, format="json").status_code, 422)

    def test_cap_is_money_received_minus_value_delivered(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("500.01"), format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("At most 500", res.data["error"])
        # a fully paid, delivered invoice has nothing to give back this way
        done = self.sale(amount_paid="2150.00")
        res = self.api.post(f"{URL}{done.id}/refund_deposit/", self.body("1.00"), format="json")
        self.assertEqual(res.status_code, 422)
        self.assertEqual(self.api.get(f"{URL}{done.id}/refund_info/").data["cap"], "0.00")

    def test_money_goes_back_the_way_it_came(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("100.00", "bank_transfer"), format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("the way the customer paid", res.data["error"])

    def test_amount_validation(self):
        inv = self.deferred_1075("500.00", "cash")
        for amount in ("0", "-5", "abc", None):
            self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body(amount), format="json").status_code, 400, amount)
        self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("10", "voucher"), format="json").status_code, 400)
        self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", {"amount": "10", "method": "cash"}, format="json").status_code, 400)  # no reason

    def test_proforma_deposit_refund_reverses_the_deposit_receipt_with_its_vat(self):
        inv = self.ok(items=[self.line(qty=1)], is_proforma=True, amount_paid="0")
        self.api.post(f"{URL}{inv.id}/pay/", {"amount": "537.50", "method": "cash"}, format="json")
        inv.refresh_from_db()
        self.assertEqual(self.gl("deposits"), D("-500"))                                      # credit 500
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("537.50"), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.gl("deposits"), D("0"))
        self.assertEqual(self.gl("vat"), D("0"))
        self.assertEqual(self.gl("cash"), D("0"))
        self.assertEqual(self.p2060(), D("0"))
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.amount_paid), ("proforma", D("0")))
        self.assert_all_balanced()

    def test_a_voided_invoice_has_nothing_to_refund(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        self.void(inv, self.api, {"reason_code": "duplicate_sale"})
        self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("1"), format="json").status_code, 422)

    def test_a_viewer_cannot_refund(self):
        inv = self.deferred_1075("500.00", "cash")
        self.assertEqual(self.v_api.post(f"{URL}{inv.id}/refund_deposit/", self.body("10"), format="json").status_code, 403)


# ═════════════════════════════════════════════════════════════════════════════
class RefundFollowsWhereTheMoneySits(WpaBase):
    """Hand-offs from the cash-handling work: a refund is paid out of the account that really holds
    the money (Gateway clearing before settlement, Bank after), and a settled gateway receipt can be refunded."""

    def gateway_invoice(self):
        from apps.sales.services import SaleService
        inv = self.deferred_1075("0", "cash", amount_paid="0")
        SaleService.record_payment_from_gateway(inv, D("500"), "PSK-1", channel="card", provider="paystack")
        inv.refresh_from_db()
        return inv

    def clearing(self):
        from apps.accounting.foundation_accounts import gateway_clearing_account
        return gateway_clearing_account(self.org)

    def test_unsettled_card_money_is_refunded_out_of_gateway_clearing(self):
        inv = self.gateway_invoice()
        self.assertEqual(self.net(self.clearing()), D("500"))
        self.assertEqual(self.void(inv, self.api).status_code, 200)
        payout = inv.refund_payouts.get()
        self.assertEqual((payout.status, payout.amount), ("pending", D("500")))
        self.assertEqual(self.p2060(), D("500"))
        self.assertEqual(self.net(self.clearing()), D("500"))             # still held until the provider pays back
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-R1"}, format="json")
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.net(self.clearing()), D("0"))
        self.assertEqual(self.gl("bank"), D("0"))

    def test_a_settled_card_receipt_can_still_be_refunded_out_of_the_bank(self):
        from apps.payments.gateway_settlement import settle
        inv = self.gateway_invoice()
        pay = inv.payments.get()
        settle(self.org, [pay.id], D("500"), self.user, provider="paystack", reference="SETTLE-1")
        self.assertEqual(self.gl("bank"), D("500"))
        res = self.void(inv, self.api)
        self.assertEqual(res.status_code, 200, res.data)                  # no longer refused
        self.assertEqual(self.p2060(), D("500"))
        payout = inv.refund_payouts.get()
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-R2"}, format="json")
        self.assertEqual(self.gl("bank"), D("0"))
        self.assertEqual(self.net(self.clearing()), D("0"))
        self.assertEqual(self.p2060(), D("0"))
        self.assert_all_balanced()


# ═════════════════════════════════════════════════════════════════════════════
class VoidAfterPartialRefund(WpaBase):
    """Accountant finding 1: a void after a part-refund must pay back only what is still held."""

    def body(self, amount, method="cash"):
        return {"amount": amount, "method": method, **REASON}

    def test_void_after_a_cash_part_refund_pays_back_only_the_rest(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("200.00"), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.gl("cash"), D("300"))
        res = self.void(inv, self.api)
        self.assertEqual(res.status_code, 200, res.data)
        inv.refresh_from_db()
        self.assertEqual(inv.status, "voided")
        paid_on_void = RefundPayout.objects.get(invoice=inv, request__kind="void") if False else \
            [p for p in inv.refund_payouts.all() if p.amount != D("200")]
        self.assertEqual([p.amount for p in paid_on_void], [D("300")])
        self.assertEqual(self.gl("cash"), D("0"))
        self.assertEqual(self.gl("ar"), D("0"))
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.gl("deposits"), D("0"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, D("0"))
        # the customer got back 500 in total, not 700
        total_back = -sum((p.amount for p in inv.payments.filter(amount__lt=0)), D("0"))
        self.assertEqual(total_back, D("500"))
        self.assert_all_balanced()

    def test_void_after_a_pending_card_part_refund_owes_exactly_the_original_payment(self):
        inv = self.deferred_1075("500.00", "bank_transfer")
        self.assertEqual(self.api.post(f"{URL}{inv.id}/refund_deposit/", self.body("200.00", "bank_transfer"),
                                       format="json").status_code, 200)
        self.assertEqual(self.p2060(), D("200"))
        self.assertEqual(self.void(inv, self.api).status_code, 200)
        self.assertEqual(self.p2060(), D("500"))                       # 200 + 300 still owed, 500 in all
        self.assertEqual(sum((p.amount for p in inv.refund_payouts.filter(status="pending")), D("0")), D("500"))
        for payout in inv.refund_payouts.all():
            self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                            {"done_on": date.today().isoformat(), "provider_reference": f"R-{payout.id}"[:30]},
                            format="json")
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.gl("bank"), D("0"))
        self.assertEqual(self.gl("ar"), D("0"))
        self.assertEqual(self.gl("deposits"), D("0"))
        self.assert_all_balanced()


# ═════════════════════════════════════════════════════════════════════════════
class ReturnRefundFollowsTheMoney(WpaBase):
    """Accountant finding 2 (a return that refunds card money) and finding 3 (who may pay it out)."""

    def clearing(self):
        from apps.accounting.foundation_accounts import gateway_clearing_account
        return gateway_clearing_account(self.org)

    def card_sale(self):
        from apps.sales.services import SaleService
        inv = self.sale(amount_paid="0", payment_method="credit")
        SaleService.record_payment_from_gateway(inv, D("2150"), "PSK-CARD", channel="card", provider="paystack")
        inv.refresh_from_db()
        return inv

    def ret(self, inv, api=None, method="bank"):
        item = inv.items.first()
        return (api or self.api).post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}],
            "reason": "defective", "refund_method": method}, format="json")

    def test_card_return_credits_2060_not_bank_and_waits_for_the_provider(self):
        inv = self.card_sale()
        self.assertEqual(self.net(self.clearing()), D("2150"))
        res = self.ret(inv, self.m_api)
        self.assertEqual(res.status_code, 201, res.data)
        payout = inv.refund_payouts.get()
        self.assertEqual((payout.status, payout.amount, payout.source_payment_id), ("pending", D("1075"), inv.payments.get(amount__gt=0).id))
        self.assertEqual(self.gl("bank"), D("0"))                         # never credited straight to Bank
        self.assertEqual(self.p2060(), D("1075"))                         # owed to the customer
        self.assertEqual(self.net(self.clearing()), D("2150"))            # still held until the provider pays it back
        note = JournalEntry.objects.get(organisation=self.org, source_type="sale_return")
        self.assertEqual(self.dr_cr(note, self.payable()), (D("0"), D("1075")))
        # the provider pays back: DR 2060, CR Gateway clearing
        res = self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                              {"done_on": date.today().isoformat(), "provider_reference": "PSK-RET1"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.net(self.clearing()), D("1075"))
        self.assertEqual(self.gl("bank"), D("0"))
        self.assert_all_balanced()

    def test_settlement_after_a_confirmed_card_return_is_not_a_gateway_fee(self):
        from apps.payments.gateway_settlement import settle
        from apps.accounting.foundation_accounts import gateway_fees_account
        inv = self.card_sale()
        self.ret(inv, self.m_api)
        payout = inv.refund_payouts.get()
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-RET2"}, format="json")
        pay = inv.payments.get(amount__gt=0)
        settle(self.org, [pay.id], D("1075"), self.user, provider="paystack", reference="SETTLE-RET")
        self.assertEqual(self.net(gateway_fees_account(self.org)), D("0"))
        self.assertEqual(self.net(self.clearing()), D("0"))
        self.assertEqual(self.gl("bank"), D("1075"))

    def test_settlement_before_the_refund_is_confirmed_pays_it_out_of_bank(self):
        from apps.payments.gateway_settlement import settle
        from apps.accounting.foundation_accounts import gateway_fees_account
        inv = self.card_sale()
        self.ret(inv, self.m_api)
        payout = inv.refund_payouts.get()
        settle(self.org, [inv.payments.get(amount__gt=0).id], D("2150"), self.user, provider="paystack", reference="S-2")
        self.assertEqual(self.net(gateway_fees_account(self.org)), D("0"))
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-RET3"}, format="json")
        self.assertEqual(self.gl("bank"), D("1075"))
        self.assertEqual(self.net(self.clearing()), D("0"))
        self.assertEqual(self.p2060(), D("0"))

    def test_cash_return_still_pays_out_of_the_till_at_once(self):
        inv = self.sale()                                                  # 2,150 cash
        res = self.ret(inv, self.m_api, "cash")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.gl("cash"), D("1075"))
        self.assertFalse(inv.refund_payouts.exists())

    # ── finding 3: who may pay money out through a return ──────────────────
    def test_a_cashier_cannot_pay_cash_or_bank_out_through_a_return(self):
        inv = self.sale()
        res = self.ret(inv, self.c_api, "cash")
        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(res.data["error"], "Ask a manager to approve this refund.")
        self.assertEqual(self.gl("cash"), D("2150"))                       # nothing moved
        self.assertFalse(inv.returns.exists())
        res = self.ret(inv, self.c_api, "bank")
        self.assertEqual(res.status_code, 403, res.data)

    def test_a_cashier_may_credit_the_customer_account_without_approval(self):
        inv = self.sale()
        res = self.ret(inv, self.c_api, "account")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.gl("cash"), D("2150"))

    def test_manager_and_owner_can_pay_out_and_it_is_audited(self):
        inv = self.sale()
        self.assertEqual(self.ret(inv, self.m_api, "cash").status_code, 201)
        row = RefundAuditEntry.objects.get(invoice=inv, new_status="return_refund")
        self.assertEqual((row.amount, row.self_approved), (D("1075"), False))
        inv2 = self.sale()
        self.assertEqual(self.ret(inv2, self.api, "cash").status_code, 201)       # the owner
        row = RefundAuditEntry.objects.get(invoice=inv2, new_status="return_refund")
        self.assertTrue(row.self_approved)                                         # flagged like a self-approved void


class GatewayClearingCheckIsNotFooled(WpaBase):
    """Accountant finding 4: refunds must not make the Gateway clearing control check cry wolf."""

    def check(self):
        from apps.accounting.control_checks import run_checks
        return next(r for r in run_checks(self.org) if r["key"] == "gateway_clearing")

    def gateway_invoice(self):
        from apps.sales.services import SaleService
        inv = self.deferred_1075("0", "cash", amount_paid="0")
        SaleService.record_payment_from_gateway(inv, D("500"), "PSK-9", channel="card", provider="paystack")
        inv.refresh_from_db()
        return inv

    def test_voided_card_invoice_with_the_refund_pending_is_not_a_variance(self):
        inv = self.gateway_invoice()
        self.assertTrue(self.check()["ok"])
        self.assertEqual(self.void(inv, self.api).status_code, 200)
        self.assertEqual(inv.refund_payouts.get().status, "pending")
        r = self.check()
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["control"], r["subledger"]), (D("500"), D("500")))

    def test_voided_card_invoice_once_the_refund_is_paid(self):
        inv = self.gateway_invoice()
        self.void(inv, self.api)
        payout = inv.refund_payouts.get()
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-V1"}, format="json")
        r = self.check()
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["control"], r["subledger"]), (D("0"), D("0")))

    def test_refund_paid_from_clearing_on_a_live_invoice_is_not_a_variance(self):
        inv = self.gateway_invoice()
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/",
                            {"amount": "200.00", "method": "card", **REASON}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        payout = inv.refund_payouts.get()
        self.assertTrue(self.check()["ok"])                                        # still pending: money held
        self.m_api.post(f"{PAYOUT_URL}{payout.id}/mark_done/",
                        {"done_on": date.today().isoformat(), "provider_reference": "PSK-L1"}, format="json")
        r = self.check()
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["control"], r["subledger"]), (D("300"), D("300")))

    def test_a_stray_posting_is_still_caught(self):
        from apps.accounting.models import JournalEntry as JE
        from apps.accounting.services import AccountingService
        self.gateway_invoice()
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.clearing_acct(), D("10"), D("0")), (self.acct("bank"), D("0"), D("10"))],
            self.user, source_type="manual_journal", source_ref="stray-gw")
        self.assertFalse(self.check()["ok"])

    def clearing_acct(self):
        from apps.accounting.foundation_accounts import gateway_clearing_account
        return gateway_clearing_account(self.org)
