"""
Year-end close locks the year, and every dated write path refuses a locked date
up front: no document, stock movement or journal is left behind.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.accounting.exceptions import PeriodLockedError
from apps.accounting.models import (
    Account, BankReconciliation, FinancialPeriod, FiscalYear, FixedAsset, JournalEntry, JournalLine,
    PeriodPostingGrant,
)
from apps.core.rls_testing import as_app_role, rls_available
from apps.accounting.services import AccountingService, CapitalisationService, safe_post_gl
from apps.accounting.tests import _upgrade_to_business
from apps.bills.models import Bill, BillPayment
from apps.expenses.models import Expense, ExpenseCategory
from apps.inventory.models import StockMovement
from apps.inventory.services import InventoryService
from apps.sales.models import Invoice, SalePayment, SaleReturn
from apps.sales.test_new_sale_and_invoice import Base, D, URL

ACC = "/api/v1/accounting"


class CloseBase(Base):
    def setUp(self):
        super().setUp()
        _upgrade_to_business(self.org)
        self.today = timezone.localdate()
        self.year = self.today.year - 1
        self.old = date(self.year, 6, 15)
        self.message = (f"{self.year} is closed. Date it in the open year, "
                        f"or ask the owner to reopen the period.")

    def acct(self, code):
        return Account.objects.get(organisation=self.org, code=code)

    def post_pnl(self, amount="1000", on=None, ref="rev"):
        return AccountingService.post_journal_entry(
            self.org, "Revenue", on or self.old,
            [(self.acct("1001"), D(amount), D("0")), (self.acct("4001"), D("0"), D(amount))],
            self.user, source_type="test", source_ref=ref)

    def close(self, year=None):
        return self.api.post(f"{ACC}/year-end-close/", {"fiscal_year": year or self.year}, format="json")

    def period(self, month=12, year=None):
        return FinancialPeriod.objects.get(organisation=self.org, year=year or self.year, month=month)

    def unlock(self, month, reason="Late correction"):
        res = self.api.post(f"{ACC}/periods/{self.period(month).id}/unlock/", {"reason": reason}, format="json")
        self.assertEqual(res.status_code, 200, res.content)

    def counts(self):
        return {m.__name__: m.objects.filter(organisation=self.org).count() for m in (
            JournalEntry, Invoice, SalePayment, SaleReturn, Bill, BillPayment, Expense,
            StockMovement, FixedAsset)}

    def assert_refused(self, res, before, message=None):
        self.assertGreaterEqual(res.status_code, 400, res.content)
        self.assertLess(res.status_code, 500, res.content)
        self.assertIn(message or self.message, res.content.decode())
        self.assertEqual(self.counts(), before)


class YearCloseLocksTests(CloseBase):
    def test_close_locks_every_month_and_marks_the_year_closed(self):
        self.post_pnl()
        FinancialPeriod.objects.create(organisation=self.org, year=self.year, month=3)
        res = self.close()
        self.assertEqual(res.status_code, 201, res.content)
        periods = FinancialPeriod.objects.filter(organisation=self.org, year=self.year)
        self.assertEqual(sorted(p.month for p in periods), list(range(1, 13)))
        self.assertTrue(all(p.is_locked for p in periods))
        self.assertTrue(FiscalYear.objects.get(organisation=self.org, year=self.year).is_closed)
        self.assertEqual(D(res.data["net_profit"]), D("1000"))

    def test_a_year_that_has_not_ended_is_refused(self):
        self.post_pnl(on=self.today)
        res = self.close(self.today.year)
        self.assertEqual(res.status_code, 422)
        self.assertIn("has not ended", res.data["error"])
        self.assertFalse(FinancialPeriod.objects.filter(organisation=self.org, is_locked=True).exists())

    def test_a_year_with_no_activity_is_still_closed_and_locked(self):
        res = self.close()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(self.period(1).is_locked)

    def test_a_failure_while_locking_rolls_the_journal_back(self):
        from unittest.mock import patch
        self.post_pnl()
        with patch.object(AccountingService, "_lock_year", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                AccountingService.close_year(self.org, self.year, created_by=self.user)
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="year_end_close").exists())

    def test_reclose_needs_unlock_then_locks_again_without_double_counting(self):
        self.post_pnl()
        self.close()
        res = self.close()
        self.assertEqual(res.status_code, 422)
        self.assertIn("already closed. Unlock December", res.data["error"])
        self.unlock(6)
        self.post_pnl("250", ref="late")
        self.unlock(12)
        res = self.close()
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(D(res.data["net_profit"]), D("1250"))
        self.assertTrue(self.period(6).is_locked and self.period(12).is_locked)
        # as at year end: one close in force, retained earnings 1,250, revenue nil
        as_at = date(self.year, 12, 31)
        self.assertEqual(AccountingService._ledger_balance(self.acct("3100"), as_of=as_at), D("1250"))
        self.assertEqual(AccountingService._ledger_balance(self.acct("4001"), as_of=as_at), D("0"))
        self.assertEqual(AccountingService._ledger_balance(self.acct("4001")), D("0"))

    def test_time_limited_grant_still_posts_into_the_closed_year(self):
        self.close()
        AccountingService.grant_period_access(self.org, self.period(6), self.user, granted_by=self.user)
        self.assertIsNotNone(self.post_pnl())
        PeriodPostingGrant.objects.filter(organisation=self.org).update(revoked=True)
        with self.assertRaisesMessage(PeriodLockedError, self.message):
            self.post_pnl(ref="again")

    def test_locked_period_cannot_be_edited_or_deleted_away(self):
        self.close()
        url = f"{ACC}/periods/{self.period(6).id}/"
        self.assertEqual(self.api.delete(url).status_code, 400)
        self.assertEqual(self.api.patch(url, {"year": self.year - 5}, format="json").status_code, 400)
        self.assertTrue(self.period(6).is_locked)


class ClosedYearWritePathTests(CloseBase):
    """Each path dated in the closed year."""

    def setUp(self):
        super().setUp()
        self.draft_source = self.post_pnl()
        self.close()

    def test_manual_journal(self):
        before = self.counts()
        res = self.api.post(f"{ACC}/journal/", {
            "description": "x", "entry_date": str(self.old), "lines": [
                {"account": str(self.acct("1001").id), "debit": "10", "credit": "0"},
                {"account": str(self.acct("4001").id), "debit": "0", "credit": "10"}]}, format="json")
        self.assert_refused(res, before)

    def test_reversal_of_a_closed_year_entry_is_dated_today(self):
        res = self.api.post(f"{ACC}/journal/{self.draft_source.id}/reverse/", {}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["entry_date"], str(self.today))

    def test_sales_invoice(self):
        before = self.counts()
        res = self.api.post(URL, self.payload(issue_date=str(self.old)), format="json")
        self.assert_refused(res, before)

    def test_sales_return(self):
        inv = self.api.post(URL, self.payload(), format="json").data
        before = self.counts()
        res = self.api.post(f"{URL}{inv['id']}/process_return/", {
            "items": [{"sale_item_id": inv["items"][0]["id"], "quantity_returned": "1"}],
            "return_date": str(self.old)}, format="json")
        self.assert_refused(res, before)

    def test_bill_and_bill_payment(self):
        before = self.counts()
        body = {"vendor_name": "V", "issue_date": str(self.old), "due_date": str(self.old),
                "status": "received", "items": [{"description": "d", "quantity": "1", "unit_cost": "100"}]}
        self.assert_refused(self.api.post("/api/v1/bills/", body, format="json"), before)
        body.update(issue_date=str(self.today), due_date=str(self.today))
        bill = self.api.post("/api/v1/bills/", body, format="json")
        self.assertEqual(bill.status_code, 201, bill.content)
        Bill.objects.filter(id=bill.data["id"]).update(status=Bill.APPROVED)
        before = self.counts()
        res = self.api.post(f"/api/v1/bills/{bill.data['id']}/pay/", {
            "amount": "100", "payment_date": str(self.old), "method": "cash"}, format="json")
        self.assert_refused(res, before)

    def test_expense_create_edit_and_delete(self):
        before = self.counts()
        body = {"description": "Fuel", "amount": "100", "expense_date": str(self.old),
                "payment_method": "cash", "category_label": "Fuel"}
        self.assert_refused(self.api.post("/api/v1/expenses/", body, format="json"), before)
        body["expense_date"] = str(self.today)
        made = self.api.post("/api/v1/expenses/", body, format="json")
        self.assertEqual(made.status_code, 201, made.content)
        before = self.counts()
        res = self.api.patch(f"/api/v1/expenses/{made.data['id']}/",
                             {"expense_date": str(self.old)}, format="json")
        self.assert_refused(res, before)
        self.assertEqual(Expense.objects.get(id=made.data["id"]).expense_date, self.today)

    def test_dated_document_with_an_unmapped_ledger_is_still_refused(self):
        """The case safe_post_gl used to hide: nothing posts, so only the guard can refuse."""
        before = self.counts()
        with self.assertRaisesMessage(PeriodLockedError, self.message):
            Expense.objects.create(organisation=self.org, description="x", amount=D("5"),
                                   expense_date=self.old, recorded_by=self.user)
        self.assertEqual(self.counts(), before)

    def test_opening_balances(self):
        before = self.counts()
        res = self.api.post(f"{ACC}/accounts/{self.acct('1001').id}/set_opening_balance/",
                            {"amount": "500", "as_of_date": str(self.old)}, format="json")
        self.assert_refused(res, before)
        res = self.api.post(f"/api/v1/customers/{self.customer.id}/set-opening-balance/",
                            {"amount": "500", "as_of_date": str(self.old)}, format="json")
        self.assert_refused(res, before)

    def test_fixed_asset_purchase_depreciation_and_disposal(self):
        before = self.counts()
        res = self.api.post(f"{ACC}/assets/", {
            "name": "Van", "category": "vehicle", "purchase_date": str(self.old),
            "purchase_cost": "1200000", "useful_life_years": 4, "funding_source": "bank"}, format="json")
        self.assert_refused(res, before)
        asset = FixedAsset.objects.create(
            organisation=self.org, name="Kit", asset_code="FA-9", purchase_date=date(self.year, 1, 1),
            purchase_cost=D("120000"), useful_life_years=4)
        before = self.counts()
        res = self.api.post(f"{ACC}/assets/run_depreciation/", {"year": self.year, "month": 6}, format="json")
        self.assert_refused(res, before)
        self.assertEqual(asset.depreciation_entries.count(), 0)
        with self.assertRaisesMessage(PeriodLockedError, self.message):
            CapitalisationService.dispose_asset(self.org, asset, disposal_date=self.old, created_by=self.user)
        self.assertEqual(self.counts(), before)


class LockedTodayWritePathTests(CloseBase):
    """Paths that are always dated today used to save the document and silently
    skip the ledger when the month was locked."""

    def lock_today(self):
        FinancialPeriod.objects.update_or_create(
            organisation=self.org, year=self.today.year, month=self.today.month,
            defaults={"is_locked": True})

    def test_invoice_payment(self):
        inv = self.api.post(URL, self.payload(payment_method="credit", amount_paid="0"), format="json")
        self.assertEqual(inv.status_code, 201, inv.content)
        self.lock_today()
        before = self.counts()
        res = self.api.post(f"{URL}{inv.data['id']}/pay/", {"amount": "100", "method": "cash"}, format="json")
        self.assert_refused(res, before, "is locked")
        self.assertEqual(Invoice.objects.get(id=inv.data["id"]).amount_paid, D("0"))

    def test_stock_adjustment_leaves_no_movement(self):
        self.lock_today()
        before = self.counts()
        with self.assertRaises(PeriodLockedError):
            InventoryService.adjust_stock(self.org, self.goods, self.wh, D("-2"), "count", self.user)
        self.assertEqual(self.counts(), before)

    def test_safe_post_gl_no_longer_swallows_a_lock(self):
        def post():
            raise PeriodLockedError("locked")
        with self.assertRaises(PeriodLockedError):
            safe_post_gl(post)

    def test_gl_health_retry_reports_the_lock(self):
        cat = ExpenseCategory.objects.create(organisation=self.org, name="Misc")
        expense = Expense.objects.create(organisation=self.org, description="x", amount=D("5"), category=cat,
                                         expense_date=self.today, recorded_by=self.user)
        self.lock_today()
        ok, err = AccountingService.retry_gl_post(self.org, "expense", str(expense.id), self.user)
        self.assertFalse(ok)
        self.assertIn("locked", err)

    def test_another_organisations_lock_does_not_apply(self):
        from apps.accounting.tests import _make_org, _make_user
        other = _make_org(_make_user("yc_other@example.com"), "Other Co")
        FinancialPeriod.objects.create(
            organisation=other, year=self.today.year, month=self.today.month, is_locked=True)
        self.assertEqual(self.api.post(URL, self.payload(), format="json").status_code, 201)

    def test_year_close_only_locks_the_requesting_organisation(self):
        from apps.accounting.tests import _make_org, _make_user
        other = _make_org(_make_user("yc_other2@example.com"), "Other Co 2")
        self.close()
        self.assertFalse(FinancialPeriod.objects.filter(organisation=other).exists())
        self.assertFalse(FiscalYear.objects.filter(organisation=other).exists())


@pytest.mark.skipif(not rls_available(), reason="Row-level security needs PostgreSQL")
class RestrictedRoleTests(CloseBase):
    """Production runs under a role that cannot bypass row-level security."""

    def test_close_and_refusal_under_the_restricted_role(self):
        self.post_pnl()
        with as_app_role():
            res = self.close()
            self.assertEqual(res.status_code, 201, res.content)
            before = self.api.post(URL, self.payload(issue_date=str(self.old)), format="json")
        self.assertIn(before.status_code, (403, 422), before.content)
        self.assertIn(self.message, before.content.decode())
        self.assertEqual(
            FinancialPeriod.objects.filter(organisation=self.org, year=self.year, is_locked=True).count(), 12)


class OtherDatedWritePathTests(CloseBase):
    """Purchases, till, credit and payroll: nothing is kept when the date is locked."""

    def lock(self, on):
        FinancialPeriod.objects.update_or_create(
            organisation=self.org, year=on.year, month=on.month, defaults={"is_locked": True})

    def _po(self):
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.suppliers.models import Supplier
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=Supplier.objects.create(organisation=self.org, name="Sup"),
            warehouse=self.wh, po_number="PO-YC-1", order_date=self.today,
            status=PurchaseOrder.Status.SENT, subtotal=D("1000"), total_amount=D("1000"), created_by=self.user)
        item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=po, product=self.goods,
            quantity_ordered=D("10"), unit_cost=D("100"), line_total=D("1000"))
        return po, item

    def test_goods_receipt_and_purchase_return(self):
        from apps.purchases.models import PurchaseReturn
        from apps.purchases.services import PurchaseReturnService, PurchaseService
        po, item = self._po()
        self.lock(self.old)
        received = [{"item_id": str(item.id), "quantity_received": D("10")}]
        before = self.counts()
        with self.assertRaises(PeriodLockedError):
            PurchaseService.receive_purchase_order(po, received, self.user, receipt_date=self.old)
        self.assertEqual(self.counts(), before)
        PurchaseService.receive_purchase_order(po, received, self.user)
        before = self.counts()
        with self.assertRaises(PeriodLockedError):
            PurchaseReturnService.process_return(
                self.org, po, [{"product_id": str(self.goods.id), "quantity": "1"}],
                return_date=self.old, created_by=self.user)
        self.assertEqual(self.counts(), before)
        self.assertFalse(PurchaseReturn.objects.filter(organisation=self.org).exists())

    def test_till_close_with_a_shortage(self):
        from apps.pos.till_services import TillService
        session = TillService.open_session(self.org, self.user, opening_float=D("1000"))
        self.lock(self.today)
        before = self.counts()
        with self.assertRaises(PeriodLockedError):
            TillService.close_session(session, self.user, {"cash": D("900")}, reason="short")
        session.refresh_from_db()
        self.assertEqual(session.status, "open")
        self.assertEqual(self.counts(), before)

    def test_customer_credit_payment(self):
        from apps.credits.models import CreditTransaction
        from apps.credits.services import CreditService
        self.lock(self.today)
        before = self.counts()
        with self.assertRaises(PeriodLockedError):
            CreditService.record_payment(self.org, self.customer, D("100"), self.user)
        self.assertEqual(self.counts(), before)
        self.assertFalse(CreditTransaction.objects.filter(organisation=self.org).exists())

    def test_payroll_paid_date_and_remittance_date(self):
        from apps.payroll.models import PayrollRun, StatutoryRemittance
        from apps.payroll.services import RemittanceService
        run = PayrollRun.objects.create(
            organisation=self.org, period_year=self.today.year, period_month=self.today.month,
            status=PayrollRun.APPROVED, processed_by=self.user)
        self.lock(self.old)
        res = self.api.post(f"/api/v1/payroll/runs/{run.id}/mark_paid/",
                            {"payment_date": str(self.old)}, format="json")
        self.assertEqual(res.status_code, 400, res.content)
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRun.APPROVED)
        row = StatutoryRemittance.objects.create(
            organisation=self.org, remittance_type=StatutoryRemittance.ITF, period_year=self.year,
            period_month=0, recipient_name="ITF", amount_due=D("100"), due_date=self.today)
        with self.assertRaises(PeriodLockedError):
            RemittanceService.mark_remitted(row, remittance_date=self.old, user=self.user)
        row.refresh_from_db()
        self.assertEqual(row.amount_paid, D("0"))


class YearCloseAccessTests(CloseBase):
    def test_a_stranger_cannot_close_or_lock_this_organisations_year(self):
        from apps.accounting.tests import _auth_client, _make_org, _make_user
        intruder = _make_user("yc_intruder@example.com")
        _upgrade_to_business(_make_org(intruder, "Intruder Co"))
        self.post_pnl()
        res = _auth_client(intruder, self.org).post(
            f"{ACC}/year-end-close/", {"fiscal_year": self.year}, format="json")
        self.assertIn(res.status_code, (403, 404), res.content)
        self.assertFalse(FinancialPeriod.objects.filter(organisation=self.org, is_locked=True).exists())
