"""
WP-A, store credit: top-up, the movement ledger (balance = sum of movements, never typed), spending,
returns to credit, cash-out with approval, statement lines, receipts, idempotency, the 2050 control
check, tenant isolation and permissions.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.accounting.foundation_accounts import customer_refunds_payable_account, opening_balance_equity_account
from apps.accounting.models import JournalEntry, JournalLine
from apps.accounting.services import AccountingService
from apps.core.models import AuditLog, IdempotencyRecord
from apps.customers import store_credit as sc
from apps.customers.models import Customer, StoreCreditMovement
from apps.sales.models import Invoice, RefundPayout, RefundRequest
from apps.sales.test_new_sale_and_invoice import D, URL, _client, _user
from apps.sales.test_wpa_refunds import WpaBase, member, REQ_URL
from apps.tenancy.services import OrganisationService

CUST = "/api/v1/customers/"



def force_update(queryset, **fields):
    """Change ledger rows the way only a database administrator could, to fake damage the control
    check must catch. On PostgreSQL the add-only trigger is switched off for this one statement."""
    from django.db import connection
    if connection.vendor != "postgresql":
        return queryset.update(**fields)
    with connection.cursor() as cur:
        cur.execute("SET LOCAL session_replication_role = replica")
        try:
            return queryset.update(**fields)
        finally:
            cur.execute("SET LOCAL session_replication_role = DEFAULT")


class ScBase(WpaBase):
    def topup(self, amount="5000", method="cash", api=None, customer=None, **extra):
        c = customer or self.customer
        body = {"amount": amount, "method": method, **extra}
        return (api or self.api).post(f"{CUST}{c.id}/store-credit/topups/", body, format="json")

    def balance(self, customer=None):
        return sc.balance_of((customer or self.customer).pk, self.org)

    def deposits_net_credit(self):
        return -self.gl("deposits")


class TopUpTests(ScBase):
    def test_cash_topup_gives_balance_receipt_history_and_one_journal(self):
        res = self.topup("5000", "cash", note="Prepayment for the festive season")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["receipt"]["receipt_number"], "SC-0001")
        self.assertEqual(res.data["receipt"]["amount"], "5000.00")
        self.assertEqual(res.data["receipt"]["balance_after"], "5000.00")
        self.assertEqual(res.data["receipt"]["customer_name"], "Ada Stores")
        self.assertEqual(self.balance(), D("5000"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.store_credit, D("5000"))
        # exactly one journal: DR Cash 5000, CR 2050 5000
        entries = list(JournalEntry.objects.filter(organisation=self.org, source_type="store_credit_topup"))
        self.assertEqual(len(entries), 1)
        self.assertEqual(self.dr_cr(entries[0], self.acct("cash")), (D("5000"), D("0")))
        self.assertEqual(self.dr_cr(entries[0], self.acct("deposits")), (D("0"), D("5000")))
        self.assertEqual(self.gl("cash"), D("5000"))
        self.assertEqual(self.deposits_net_credit(), D("5000"))
        hist = self.api.get(f"{CUST}{self.customer.id}/store-credit/").data
        self.assertEqual(hist["balance"], "5000.00")
        self.assertEqual([(m["kind"], m["amount"], m["receipt_number"]) for m in hist["movements"]],
                         [("topup", "5000.00", "SC-0001")])
        self.assert_all_balanced()

    def test_bank_and_card_land_in_the_bank_and_the_receipts_count_up(self):
        self.assertEqual(self.topup("1000", "bank_transfer", reference="TRF-1").status_code, 201)
        res = self.topup("2000", "card", reference="POS-77")
        self.assertEqual(res.data["receipt"]["receipt_number"], "SC-0002")
        self.assertEqual(self.gl("bank"), D("3000"))
        self.assertEqual(self.gl("cash"), D("0"))

    def test_a_named_bank_account_is_used(self):
        from apps.accounting.models import Account, AccountType
        acct = Account.objects.create(
            organisation=self.org, code="1099", name="Second bank", account_type=AccountType.ASSET,
            account_group="Asset", normal_balance="debit")
        res = self.topup("700", "bank_transfer", reference="R1", bank_account=str(acct.id))
        self.assertEqual(res.status_code, 201, res.data)
        e = JournalEntry.objects.get(organisation=self.org, source_type="store_credit_topup")
        self.assertEqual(self.dr_cr(e, acct), (D("700"), D("0")))
        self.assertEqual(self.gl("bank"), D("0"))

    def test_a_bank_account_of_another_business_or_a_liability_is_refused(self):
        other_user = _user("sc_foreign@example.com")
        other_org = OrganisationService.create_organisation(
            name="Foreign", owner=other_user, extra={"currency": "NGN", "country": "NG"})
        foreign = AccountingService._mapped_or_code(other_org, "bank_account", "1020")
        res = self.topup("700", "bank_transfer", reference="R1", bank_account=str(foreign.id))
        self.assertEqual(res.status_code, 400)
        liability = self.acct("deposits")
        self.assertEqual(self.topup("700", "bank_transfer", reference="R1", bank_account=str(liability.id)).status_code, 400)
        self.assertEqual(self.balance(), D("0"))

    def test_validation_blocks_bad_amounts_missing_references_and_future_dates(self):
        for amount in ("0", "-100", "abc", "", None, "50000000.01"):
            res = self.topup(amount, "cash")
            self.assertEqual(res.status_code, 400, f"{amount!r}: {res.data}")
        self.assertEqual(self.topup("100", "bank_transfer").status_code, 400)            # no reference
        self.assertEqual(self.topup("100", "card", reference="  ").status_code, 400)
        self.assertEqual(self.topup("100", "voucher").status_code, 400)                  # unknown method
        future = (date.today() + timedelta(days=2)).isoformat()
        self.assertEqual(self.topup("100", "cash", date=future).status_code, 400)
        self.assertEqual(self.balance(), D("0"))
        self.assertEqual(StoreCreditMovement.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.filter(source_type="store_credit_topup").count(), 0)

    def test_an_inactive_customer_cannot_take_credit(self):
        Customer.objects.filter(pk=self.customer.pk).update(is_active=False)
        self.assertEqual(self.topup("100", "cash").status_code, 400)

    def test_a_locked_period_refuses_the_topup_and_leaves_nothing(self):
        from apps.accounting.models import FinancialPeriod
        today = date.today()
        FinancialPeriod.objects.update_or_create(
            organisation=self.org, year=today.year, month=today.month, defaults={"is_locked": True})
        res = self.topup("100", "cash")
        self.assertGreaterEqual(res.status_code, 400)
        self.assertEqual(StoreCreditMovement.objects.count(), 0)

    def test_the_customer_api_cannot_type_the_balance(self):
        self.topup("5000")
        res = self.api.patch(f"{CUST}{self.customer.id}/", {"store_credit": "9999"}, format="json")
        self.assertIn(res.status_code, (200, 400))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.store_credit, D("5000"))
        res = self.api.post(CUST, {"name": "New", "code": "NEW1", "store_credit": "500"}, format="json")
        self.assertEqual(Customer.objects.get(code="NEW1").store_credit, D("0"))

    def test_the_topup_is_audit_logged(self):
        self.topup("5000", "cash")
        log = AuditLog.objects.filter(organisation_id=self.org.id, model_name="StoreCredit").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes["store_credit_topup"]["new"]["receipt"], "SC-0001")

    def test_receipt_again_and_only_for_topups_of_this_customer(self):
        res = self.topup("5000")
        mid = res.data["movement"]["id"]
        again = self.api.get(f"{CUST}{self.customer.id}/store-credit/receipts/{mid}/")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data["receipt_number"], "SC-0001")
        other = Customer.objects.create(organisation=self.org, code="C2", name="Other")
        self.assertEqual(self.api.get(f"{CUST}{other.id}/store-credit/receipts/{mid}/").status_code, 404)


class SpendReturnVoidTests(ScBase):
    def setUp(self):
        super().setUp()
        self.topup("5000")

    def spend(self, credit, amount_paid="0", **over):
        return self.ok(items=[self.line(self.service, 1, "3000")], credit_applied=str(credit), amount_paid=amount_paid,
                       **over)

    def test_acceptance_new_sale_of_3000_using_credit_leaves_2000_and_history_shows_it(self):
        inv = self.spend("3000")
        self.assertEqual(self.balance(), D("2000"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.store_credit, D("2000"))
        hist = self.api.get(f"{CUST}{self.customer.id}/store-credit/").data["movements"]
        self.assertEqual([(m["kind"], m["amount"], m["balance_after"], m["invoice_number"]) for m in hist],
                         [("spent", "-3000.00", "2000.00", inv.invoice_number),
                          ("topup", "5000.00", "5000.00", "")])
        # the sale debits 2050 for the credit used
        self.assertEqual(self.deposits_net_credit(), D("2000"))

    def test_spending_more_than_the_balance_is_refused(self):
        res = self.post(items=[self.line(self.service, 1, "9000")], credit_applied="6000", amount_paid="3000")
        self.assertEqual(res.status_code, 422)
        self.assertIn("only has 5000", res.data["error"])
        self.assertEqual(self.balance(), D("5000"))

    def test_two_tills_spending_the_last_credit_only_one_succeeds(self):
        self.spend("3000")
        self.spend("2000")                                              # balance now 0
        stale = Customer.objects.get(pk=self.customer.pk)               # a till still holding an old copy
        from apps.sales.services import SaleService
        with self.assertRaises(ValueError):
            SaleService.create_sale(
                organisation=self.org, created_by=self.user, customer=stale, warehouse=self.wh,
                items=[{"product_id": self.service.id, "quantity": 1, "unit_price": "1000"}],
                payment_method="cash", amount_paid=D("0"), credit_applied=D("1000"))
        self.assertEqual(self.balance(), D("0"))
        self.assertEqual(StoreCreditMovement.objects.filter(kind="spent").count(), 2)

    def test_void_of_that_sale_gives_the_credit_back_and_history_says_reversed_on_void(self):
        inv = self.spend("2000")                                        # 1000 still owed, so it can be voided
        self.assertEqual(self.balance(), D("3000"))
        self.assertEqual(self.void(inv, self.api, {"reason_code": "customer_cancelled"}).status_code, 200)
        self.assertEqual(self.balance(), D("5000"))
        kinds = list(StoreCreditMovement.objects.filter(customer=self.customer).order_by("created_at").values_list("kind", flat=True))
        self.assertEqual(kinds, ["topup", "spent", "void_restored"])
        self.assertEqual(self.deposits_net_credit(), D("5000"))
        self.assertEqual(self.p2060(), D("0"))                          # credit is not "money received": no 2060

    def test_example_return_of_a_1075_store_credit_sale_credits_2050_in_two_steps(self):
        """ruling: sale 1,075 paid by credit, full return: DR Sales returns 1,000, DR Output VAT 75,
        CR 2050 1,075 (as two steps: credit note against AR, then DR AR CR 2050); stock back."""
        Customer.objects.filter(pk=self.customer.pk).update(outstanding_balance=0)
        inv = self.ok(items=[self.line(self.taxed, 1, "1000")], credit_applied="1075", amount_paid="0")
        self.assertEqual((inv.total_amount, inv.tax_amount, inv.status), (D("1075"), D("75"), "paid"))
        self.assertEqual(self.balance(), D("3925"))
        item = inv.items.first()
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], "reason": "defective"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        note = JournalEntry.objects.get(organisation=self.org, source_type="sale_return")
        self.assertEqual(self.dr_cr(note, self.acct("revenue")), (D("1000"), D("0")))          # DR Sales returns 1000
        self.assertEqual(self.dr_cr(note, self.acct("vat")), (D("75"), D("0")))                # DR Output VAT 75
        self.assertEqual(self.dr_cr(note, self.acct("ar")), (D("0"), D("1075")))               # step 1: CR AR
        self.assertEqual(self.dr_cr(note, self.acct("inventory")), (D("600"), D("0")))         # stock back
        self.assertEqual(self.dr_cr(note, self.acct("cogs")), (D("0"), D("600")))
        step2 = JournalEntry.objects.get(organisation=self.org, source_type="store_credit_return")
        self.assertEqual(self.dr_cr(step2, self.acct("ar")), (D("1075"), D("0")))              # step 2: DR AR
        self.assertEqual(self.dr_cr(step2, self.acct("deposits")), (D("0"), D("1075")))        # CR 2050
        self.assertEqual(self.gl("ar"), D("0"))                                                # no negative receivable
        self.assertEqual(self.balance(), D("5000"))                                            # credit is back
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.outstanding_balance, self.customer.store_credit), (D("0"), D("5000")))
        self.assertEqual(self.deposits_net_credit(), D("5000"))
        self.assertEqual(self.on_hand(self.taxed), D("100"))
        self.assert_all_balanced()
        rtn = inv.sale_return_set.first() if hasattr(inv, "sale_return_set") else None
        from apps.sales.models import SaleReturn
        self.assertEqual(SaleReturn.objects.get(invoice=inv).store_credit_amount, D("1075"))
        self.assertEqual(sc.deposits_reconciliation(self.org)["variance"], D("0"))

    def test_return_with_store_credit_refund_method_moves_what_was_paid_into_credit(self):
        inv = self.sale(amount_paid="2150.00")                          # paid in cash, delivered
        item = inv.items.first()
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "2"}], "refund_method": "store_credit"},
            format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.balance(), D("7150"))                     # 5000 + 2150
        self.assertEqual(self.gl("cash"), D("7150"))                    # no cash went out: top-up 5000 + sale 2150
        self.assertEqual(self.gl("ar"), D("0"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, D("0"))
        self.assertEqual(self.deposits_net_credit(), D("7150"))
        # the same money cannot also be refunded in cash
        again = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], "refund_method": "cash"}, format="json")
        self.assertEqual(again.status_code, 422)                         # nothing left to return
        self.assertEqual(sc.deposits_reconciliation(self.org)["variance"], D("0"))
        self.assert_all_balanced()

    def test_a_walk_in_sale_cannot_refund_to_store_credit(self):
        inv = self.sale(amount_paid="2150.00", customer_id=None)
        item = inv.items.first()
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], "refund_method": "store_credit"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("named customer", res.data["error"])

    def test_statement_shows_all_four_kinds_with_credit_apart_from_what_is_owed(self):
        inv = self.spend("2000")
        self.void(inv, self.api, {"reason_code": "customer_cancelled"})
        inv2 = self.ok(items=[self.line(self.taxed, 1, "1000")], credit_applied="1075", amount_paid="0")
        item = inv2.items.first()
        self.api.post(f"{URL}{inv2.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}]}, format="json")
        today = date.today().isoformat()
        res = self.api.get(f"{CUST}{self.customer.id}/statement/?date_from={today}&date_to={today}")
        self.assertEqual(res.status_code, 200)
        block = res.data["store_credit"]
        self.assertEqual({l["type"] for l in block["lines"]}, {"topup", "spent", "void_restored", "returned"})
        self.assertEqual((block["opening"], block["closing"]), ("0.00", "5000.00"))
        self.assertIn("balance_due", res.data["summary"])              # what is owed, kept apart
        self.assertEqual(block["lines"][-1]["balance"], block["closing"])


class CashOutTests(ScBase):
    def setUp(self):
        super().setUp()
        self.topup("5000")

    def cash_out(self, api, amount="2000", method="cash", **over):
        body = {"amount": amount, "method": method, "reason_code": "customer_cancelled",
                "reason_note": "Customer is leaving town", **over}
        return api.post(f"{CUST}{self.customer.id}/store-credit/cash-out/", body, format="json")

    def test_cashier_asks_and_nothing_moves_until_a_manager_approves(self):
        res = self.cash_out(self.c_api)
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(self.balance(), D("5000"))
        req = RefundRequest.objects.get(kind="credit_cash_out")
        self.assertEqual((req.status, req.amount, req.customer_id), ("pending", D("2000"), self.customer.id))
        self.assertEqual(self.m_api.post(f"{REQ_URL}{req.id}/approve/", {}, format="json").status_code, 200)
        self.assertEqual(self.balance(), D("3000"))
        # DR 2050 CR 2060, then cash paid out DR 2060 CR Cash
        e = JournalEntry.objects.get(organisation=self.org, source_type="store_credit_cash_out")
        self.assertEqual(self.dr_cr(e, self.acct("deposits")), (D("2000"), D("0")))
        self.assertEqual(self.dr_cr(e, customer_refunds_payable_account(self.org)), (D("0"), D("2000")))
        paid = JournalEntry.objects.get(organisation=self.org, source_type="refund_payout")
        self.assertEqual(self.dr_cr(paid, self.acct("cash")), (D("0"), D("2000")))
        self.assertEqual(self.gl("cash"), D("3000"))
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(sc.deposits_reconciliation(self.org)["variance"], D("0"))

    def test_owner_self_approves_and_a_bank_cash_out_waits_for_confirmation(self):
        res = self.cash_out(self.api, "1000", "bank_transfer")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["outcome"], "paid_out")
        req = RefundRequest.objects.get(kind="credit_cash_out")
        self.assertTrue(req.self_approved)
        payout = RefundPayout.objects.get(customer=self.customer)
        self.assertEqual((payout.status, payout.invoice_id), ("pending", None))
        self.assertEqual(self.p2060(), D("1000"))
        self.assertEqual(sc.balance_of(self.customer.pk, self.org), D("4000"))
        self.assertEqual(self.m_api.post(f"/api/v1/sales/refund-payouts/{payout.id}/mark_done/", {
            "done_on": date.today().isoformat(), "provider_reference": "TRF-9"}, format="json").status_code, 200)
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(sc.deposits_reconciliation(self.org)["variance"], D("0"))

    def test_cannot_cash_out_more_than_the_balance_or_without_a_reason(self):
        self.assertEqual(self.cash_out(self.api, "5000.01").status_code, 422)
        self.assertEqual(self.cash_out(self.api, "0").status_code, 400)
        self.assertEqual(self.cash_out(self.api, "10", reason_code="").status_code, 400)
        self.assertEqual(self.cash_out(self.api, "10", method="voucher").status_code, 400)
        self.assertEqual(self.balance(), D("5000"))

    def test_a_second_open_request_is_refused(self):
        self.assertEqual(self.cash_out(self.c_api).status_code, 202)
        self.assertEqual(self.cash_out(self.c_api, "100").status_code, 409)

    def test_cash_out_cash_goes_through_the_till(self):
        from apps.pos.till_services import TillService
        session = TillService.open_session(self.org, self.user, opening_float=D("100"))
        self.topup("1000", "cash")
        self.assertEqual(TillService.expected_cash(session), D("1100"))
        self.cash_out(self.api, "400")
        self.assertEqual(TillService.expected_cash(session), D("700"))


class IsolationAndPermissions(ScBase):
    def setUp(self):
        super().setUp()
        self.other_owner = _user("sc_other_owner@example.com")
        self.other_org = OrganisationService.create_organisation(
            name="Other", owner=self.other_owner, extra={"currency": "NGN", "country": "NG"})
        self.o_api = _client(self.other_owner, self.other_org)
        self.topup("5000")

    def test_another_organisation_gets_404_on_every_store_credit_endpoint(self):
        mid = StoreCreditMovement.objects.first().id
        base = f"{CUST}{self.customer.id}/store-credit/"
        self.assertEqual(self.o_api.get(base).status_code, 404)
        self.assertEqual(self.o_api.post(base + "topups/", {"amount": "10", "method": "cash"}, format="json").status_code, 404)
        self.assertEqual(self.o_api.get(f"{base}receipts/{mid}/").status_code, 404)
        self.assertEqual(self.o_api.post(base + "cash-out/", {"amount": "10", "method": "cash", "reason_code": "other",
                                                               "reason_note": "xxxxxxxxxxxxxxx"}, format="json").status_code, 404)
        self.assertEqual(self.balance(), D("5000"))

    def test_movements_are_scoped_to_the_organisation(self):
        theirs = Customer.objects.create(organisation=self.other_org, code="T1", name="Theirs")
        self.assertEqual(self.topup("100", customer=theirs).status_code, 404)           # not mine
        res = self.o_api.post(f"{CUST}{theirs.id}/store-credit/topups/", {"amount": "100", "method": "cash"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(StoreCreditMovement.objects.filter(organisation=self.other_org).count(), 1)
        self.assertEqual(StoreCreditMovement.objects.filter(organisation=self.org).count(), 1)
        self.assertEqual(sc.deposits_reconciliation(self.other_org)["store_credit_total"], D("100"))
        self.assertEqual(sc.deposits_reconciliation(self.org)["store_credit_total"], D("5000"))

    def test_a_service_call_cannot_cross_organisations(self):
        theirs = Customer.objects.create(organisation=self.other_org, code="T1", name="Theirs")
        with self.assertRaises(sc.StoreCreditError):
            sc.topup(self.org, theirs, D("10"), "cash", actor=self.user)
        with self.assertRaises(sc.StoreCreditError):
            sc._move(self.org, theirs.pk, "topup", D("10"))

    def test_roles(self):
        self.assertEqual(self.topup("10", api=self.v_api).status_code, 403)             # viewer
        nothing = member(self.org, "sc_nothing@example.com", "staff", sales="edit", customers=None)
        self.assertEqual(self.topup("10", api=_client(nothing, self.org)).status_code, 403)
        view_only = member(self.org, "sc_viewonly@example.com", "staff", sales="edit", customers="view")
        self.assertEqual(self.topup("10", api=_client(view_only, self.org)).status_code, 403)
        self.assertEqual(self.topup("10", api=self.c_api).status_code, 201)             # cashier with customers rights
        self.assertEqual(self.v_api.get(f"{CUST}{self.customer.id}/store-credit/").status_code, 403)   # staff and above only

    def test_the_movement_ledger_cannot_be_deleted(self):
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            StoreCreditMovement.objects.first().delete()


class IdempotencyTests(ScBase):
    def test_a_retried_topup_is_one_topup_with_the_same_receipt(self):
        a = self.api.post(f"{CUST}{self.customer.id}/store-credit/topups/", {"amount": "500", "method": "cash"},
                          format="json", HTTP_IDEMPOTENCY_KEY="topup-1")
        b = self.api.post(f"{CUST}{self.customer.id}/store-credit/topups/", {"amount": "500", "method": "cash"},
                          format="json", HTTP_IDEMPOTENCY_KEY="topup-1")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(a.data["receipt"]["receipt_number"], b.data["receipt"]["receipt_number"])
        self.assertEqual(StoreCreditMovement.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.filter(source_type="store_credit_topup").count(), 1)
        self.assertEqual(self.balance(), D("500"))

    def test_the_same_key_for_a_different_amount_is_a_conflict(self):
        url = f"{CUST}{self.customer.id}/store-credit/topups/"
        self.api.post(url, {"amount": "500", "method": "cash"}, format="json", HTTP_IDEMPOTENCY_KEY="topup-2")
        res = self.api.post(url, {"amount": "900", "method": "cash"}, format="json", HTTP_IDEMPOTENCY_KEY="topup-2")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.balance(), D("500"))

    def test_a_refused_topup_does_not_use_up_the_key(self):
        url = f"{CUST}{self.customer.id}/store-credit/topups/"
        bad = self.api.post(url, {"amount": "500", "method": "bank_transfer"}, format="json", HTTP_IDEMPOTENCY_KEY="topup-3")
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(IdempotencyRecord.objects.filter(key__contains="topup-3").exists())
        ok = self.api.post(url, {"amount": "500", "method": "bank_transfer", "reference": "R"}, format="json",
                           HTTP_IDEMPOTENCY_KEY="topup-3")
        self.assertEqual(ok.status_code, 201)


class ControlCheckAndOpeningTests(ScBase):
    def test_balances_equal_gl_2050_through_a_busy_day(self):
        self.topup("5000")
        inv = self.ok(items=[self.line(self.service, 1, "1000")], credit_applied="1000", amount_paid="0")
        self.deferred_1075("500.00", "cash")                              # money held for an undelivered sale
        recon = sc.deposits_reconciliation(self.org)
        self.assertTrue(recon["reconciled"], recon)
        self.assertEqual(recon["drift"], [])
        self.assertEqual(recon["store_credit_total"], D("4000"))
        self.void(inv, self.api, {"reason_code": "customer_cancelled"})
        self.assertTrue(sc.deposits_reconciliation(self.org)["reconciled"])

    def test_drift_between_the_cached_balance_and_the_movements_is_flagged(self):
        self.topup("5000")
        Customer.objects.filter(pk=self.customer.pk).update(store_credit=D("6000"))
        drift = sc.deposits_reconciliation(self.org)["drift"]
        self.assertEqual([(d["customer_id"], d["cached"], d["movements"]) for d in drift],
                         [(str(self.customer.id), D("6000"), D("5000"))])

    def checks(self):
        health = AccountingService.get_gl_health(self.org)
        return health, {c["key"]: c for c in health["control_checks"]["checks"]}

    def test_a_gap_against_the_ledger_is_flagged_and_shows_in_gl_health(self):
        self.topup("5000")
        force_update(StoreCreditMovement.objects.filter(customer=self.customer), amount=D("4900"))
        health, by_key = self.checks()
        self.assertFalse(by_key["customer_deposits"]["ok"])
        self.assertEqual(D(by_key["customer_deposits"]["variance"]), D("100"))
        self.assertFalse(health["control_checks"]["all_ok"])
        self.assertIn("refunds_payable", by_key)

    def test_gl_health_is_clean_when_everything_agrees(self):
        self.topup("5000")
        _health, by_key = self.checks()
        self.assertTrue(by_key["customer_deposits"]["ok"])
        self.assertTrue(by_key["refunds_payable"]["ok"])

    def test_the_daily_task_alerts_the_managers_on_a_gap_and_is_quiet_otherwise(self):
        from apps.customers.tasks import check_store_credit_balances
        from apps.notifications.models import Notification
        self.topup("5000")
        check_store_credit_balances.apply()
        self.assertFalse(Notification.objects.filter(title__startswith="Customer deposits").exists())
        force_update(StoreCreditMovement.objects.filter(customer=self.customer), amount=D("4000"))
        check_store_credit_balances.apply()
        self.assertTrue(Notification.objects.filter(recipient=self.user, title__startswith="Customer deposits").exists())

    def test_opening_balances_only_through_the_documented_entry(self):
        other = Customer.objects.create(organisation=self.org, code="C2", name="Second")
        entry = sc.post_opening_balances(
            self.org, [{"customer_code": "C1", "amount": "1500"}, {"customer_id": str(other.id), "amount": "500"}],
            actor=self.user, entry_date=date.today() - timedelta(days=1), document_ref="Signed list 2026-11-24")
        self.assertEqual(self.dr_cr(entry, opening_balance_equity_account(self.org)), (D("2000"), D("0")))
        self.assertEqual(self.dr_cr(entry, self.acct("deposits")), (D("0"), D("2000")))
        self.assertEqual(self.balance(), D("1500"))
        self.assertEqual(self.balance(other), D("500"))
        self.assertTrue(sc.deposits_reconciliation(self.org)["reconciled"])
        self.assertEqual(StoreCreditMovement.objects.filter(kind="opening", source_ref="Signed list 2026-11-24").count(), 2)
        with self.assertRaises(sc.StoreCreditError):
            sc.post_opening_balances(self.org, [{"customer_code": "C1", "amount": "1"}], actor=self.user,
                                     entry_date=date.today(), document_ref=" ")
        with self.assertRaises(sc.StoreCreditError):
            sc.post_opening_balances(self.org, [{"customer_code": "NOPE", "amount": "1"}], actor=self.user,
                                     entry_date=date.today(), document_ref="x")
        # and the customer form cannot do it
        self.api.patch(f"{CUST}{self.customer.id}/", {"store_credit": "9999"}, format="json")
        self.assertEqual(self.balance(), D("1500"))
