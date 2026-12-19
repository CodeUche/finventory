"""
Ledger-trust regression tests: the books must be right before profit is read
from them. One class per item; each uses explicit numbers.
"""

from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.sales import refunds
from apps.accounting.management.commands.repair_vat_input_account import Command as RepairVatCommand
from apps.accounting.exceptions import PeriodLockedError
from apps.accounting.models import (
    Account, AccountMapping, AccountType, FinancialPeriod, JournalEntry, JournalLine,
)
from apps.accounting.services import AccountingService, AccountMappingService
from apps.accounting.tests import _make_org, _make_user, _upgrade_to_business

D = Decimal
ZERO = Decimal("0")


def acct(org, code):
    return Account.objects.get(organisation=org, code=code)


def bal(org, code):
    return AccountingService._ledger_balance(acct(org, code))


def _setup(email, name):
    user = _make_user(email)
    org = _make_org(user, name)
    _upgrade_to_business(org)
    return user, org


class VatInputMappingTests(TestCase):
    """Item 1: ONE Input VAT account for every flow."""

    def setUp(self):
        self.user, self.org = _setup("vi_owner@example.com", "VI Org")

    def test_new_org_auto_maps_input_vat_to_1400_not_prepaid(self):
        mapping = AccountMapping.objects.filter(organisation=self.org).first()
        if mapping:
            mapping.delete()
        self.assertEqual(AccountMappingService.resolve(self.org, "vat_input_account").code, "1400")

    def test_suggest_also_prefers_1400(self):
        self.assertEqual(AccountMappingService.suggest(self.org, "vat_input_account").code, "1400")

    def test_bill_approved_journal_uses_the_mapped_input_vat_account(self):
        from apps.bills.models import Bill, BillItem
        from apps.suppliers.models import Supplier

        mapping = AccountMappingService.get_or_create_mapping(self.org)
        custom = Account.objects.create(
            organisation=self.org, code="1499", name="My Input VAT", account_type=AccountType.ASSET)
        mapping.vat_input_account = custom
        mapping.save()
        supplier = Supplier.objects.create(organisation=self.org, name="Sup", vat_registered="yes")
        bill = Bill.objects.create(
            organisation=self.org, supplier=supplier, bill_number="B-VI-1", status=Bill.APPROVED,
            issue_date=date.today(), due_date=date.today(), subtotal=D("1000"), tax_amount=D("75"),
            total_amount=D("1075"), amount_due=D("1075"), created_by=self.user,
        )
        BillItem.objects.create(organisation=self.org, bill=bill, description="x", quantity=1,
                                unit_cost=D("1000"), line_total=D("1000"))
        AccountingService.post_bill_approved_journal(self.org, bill, self.user)
        self.assertEqual(AccountingService._ledger_balance(custom), D("75"))
        self.assertEqual(bal(self.org, "1400"), ZERO)

    def test_bill_without_vat_needs_no_input_vat_mapping(self):
        from apps.bills.models import Bill
        from apps.suppliers.models import Supplier

        mapping = AccountMappingService.get_or_create_mapping(self.org)
        mapping.vat_input_account = None
        mapping.save()
        supplier = Supplier.objects.create(organisation=self.org, name="Sup2")
        bill = Bill.objects.create(
            organisation=self.org, supplier=supplier, bill_number="B-VI-2", status=Bill.APPROVED,
            issue_date=date.today(), due_date=date.today(), subtotal=D("500"), tax_amount=D("0"),
            total_amount=D("500"), amount_due=D("500"), created_by=self.user,
        )
        entry = AccountingService.post_bill_approved_journal(self.org, bill, self.user)
        self.assertIsNotNone(entry)


class VatInputRepairCommandTests(TestCase):
    """Item 1 repair: org on 1300; bill VAT 75 and return VAT 7.5 end at 1400 = 67.5, 1300 = 0."""

    def setUp(self):
        self.user, self.org = _setup("vr_owner@example.com", "VR Org")
        mapping = AccountMappingService.get_or_create_mapping(self.org)
        mapping.vat_input_account = acct(self.org, "1300")
        mapping.save()
        today = timezone.now().date()
        inv, ap = acct(self.org, "1200"), acct(self.org, "2001")
        p = acct(self.org, "1300")
        # Goods received: net 1000, VAT 75 (booked to the wrong account, 1300)
        AccountingService.post_journal_entry(
            self.org, "Goods received PO-1", today,
            [(inv, D("1000"), ZERO), (p, D("75"), ZERO), (ap, ZERO, D("1075"))],
            self.user, ref="PO-1", source_type="po_receipt", source_ref="po-1")
        # Purchase return: net 100, VAT 7.5
        AccountingService.post_journal_entry(
            self.org, "Purchase return", today,
            [(ap, D("107.5"), ZERO), (inv, ZERO, D("100")), (p, ZERO, D("7.5"))],
            self.user, ref="PR-1", source_type="purchase_return", source_ref="pr-1")
        # An unrelated debit on 1300 (a genuine prepayment) must NOT be moved.
        AccountingService.post_journal_entry(
            self.org, "Insurance prepaid", today,
            [(p, D("500"), ZERO), (acct(self.org, "1002"), ZERO, D("500"))],
            self.user, ref="PP-1", source_type="manual", source_ref="pp-1")

    def _run(self, *args):
        out = StringIO()
        call_command("repair_vat_input_account", "--org", str(self.org.id), *args, stdout=out)
        return out.getvalue()

    def test_dry_run_reports_and_changes_nothing(self):
        before = JournalEntry.objects.filter(organisation=self.org).count()
        out = self._run()
        self.assertIn("DRY RUN", out)
        self.assertIn("67.50", out)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), before)
        mapping = AccountMapping.objects.get(organisation=self.org)
        self.assertEqual(mapping.vat_input_account.code, "1300")
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "1300"), D("567.5"))

    def test_apply_moves_vat_and_repoints_mapping(self):
        out = self._run("--apply")
        self.assertIn("REPAIRED", out)
        self.assertEqual(bal(self.org, "1400"), D("67.5"))
        # 1300 keeps only the genuine 500 prepayment
        self.assertEqual(bal(self.org, "1300"), D("500"))
        mapping = AccountMapping.objects.get(organisation=self.org)
        self.assertEqual(mapping.vat_input_account.code, "1400")
        reclass = JournalEntry.objects.get(organisation=self.org, source_type="vat_input_reclass")
        self.assertEqual(sum(l.debit for l in reclass.lines.all()), sum(l.credit for l in reclass.lines.all()))
        self.assertIn("Reclass Input VAT", reclass.description)

    def test_report_has_monthly_subtotals_and_the_hand_keyed_note_and_months_in_the_narrative(self):
        out = self._run("--apply")
        month = timezone.now().date().strftime("%Y-%m")
        self.assertIn("By month of the original entries", out)
        self.assertIn(f"{month}", out)
        self.assertIn("left alone for the accountant", out)
        reclass = JournalEntry.objects.get(organisation=self.org, source_type="vat_input_reclass")
        self.assertIn(f"Original months: {month} 67.50", reclass.description)

    def test_apply_is_idempotent(self):
        self._run("--apply")
        count = JournalEntry.objects.filter(organisation=self.org).count()
        out = self._run("--apply")
        self.assertIn("fine", out)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), count)
        self.assertEqual(bal(self.org, "1400"), D("67.5"))

    def test_creates_1400_when_missing(self):
        Account.objects.filter(organisation=self.org, code="1400").delete()
        self._run("--apply")
        self.assertEqual(bal(self.org, "1400"), D("67.5"))

    def test_locked_period_blocks_and_changes_nothing(self):
        today = timezone.now().date()
        FinancialPeriod.objects.create(organisation=self.org, year=today.year, month=today.month, is_locked=True)
        before = JournalEntry.objects.filter(organisation=self.org).count()
        out = self._run("--apply")
        self.assertIn("BLOCKED", out)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), before)
        self.assertEqual(AccountMapping.objects.get(organisation=self.org).vat_input_account.code, "1300")

    def test_org_already_on_1400_is_left_alone(self):
        other_user, other = _setup("vr2_owner@example.com", "VR Org 2")
        before = JournalEntry.objects.filter(organisation=other).count()
        out = StringIO()
        call_command("repair_vat_input_account", "--org", str(other.id), "--apply", stdout=out)
        self.assertIn("fine", out.getvalue())
        self.assertEqual(JournalEntry.objects.filter(organisation=other).count(), before)

    def test_other_organisations_are_never_touched(self):
        other_user, other = _setup("vr3_owner@example.com", "VR Org 3")
        m = AccountMappingService.get_or_create_mapping(other)
        m.vat_input_account = acct(other, "1300")
        m.save()
        self._run("--apply")  # --org limits it to self.org
        m.refresh_from_db()
        self.assertEqual(m.vat_input_account.code, "1300")


class PoBillRetryTests(TestCase):
    """GL Health Retry and the purchase-order flow under the 0.4.3 rules: a receipt posts DR Inventory /
    CR Goods Received Not Invoiced (no VAT, no bill); a failed receipt leaves nothing behind; a PO billed
    BEFORE its goods arrived is retried through its own journal; a normal bill retries as a bill."""

    def setUp(self):
        from unittest.mock import patch
        from apps.inventory.models import Product, Warehouse
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.suppliers.models import Supplier

        self.patch = patch
        self.user, self.org = _setup("pr_owner@example.com", "PR Org")
        # A supplier we can rely on (VAT registered), so the claim follows the plain rule.
        self.supplier = Supplier.objects.create(organisation=self.org, name="Acme", vat_registered="yes")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.product = Product.objects.create(
            organisation=self.org, sku="R-1", name="Widget", product_type="physical",
            cost_price=D("100"), selling_price=D("150"))
        self.po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.supplier, warehouse=self.wh, po_number="PO-RETRY-1",
            order_date=date.today(), status=PurchaseOrder.Status.SENT,
            subtotal=D("1000"), tax_amount=D("75"), total_amount=D("1075"), created_by=self.user)
        self.item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=self.po, product=self.product,
            quantity_ordered=D("10"), unit_cost=D("100"), tax_rate=D("7.5"), line_total=D("1000"))

    def _receive(self, qty, fail=False):
        from apps.purchases.services import PurchaseService
        self.po.refresh_from_db()
        args = [{"item_id": str(self.item.id), "quantity_received": qty}]
        if fail:
            with self.patch.object(AccountingService, "post_journal_entry", side_effect=RuntimeError("ledger down")):
                PurchaseService.receive_purchase_order(self.po, args, self.user)
        else:
            PurchaseService.receive_purchase_order(self.po, args, self.user)

    def _bill(self):
        from apps.bills.models import Bill
        return Bill.objects.get(organisation=self.org, source_purchase_order=self.po)

    def _assert_books(self, inventory, vat, ap_credit, expense=D("0"), grni=D("0")):
        self.assertEqual(bal(self.org, "1200"), inventory)
        self.assertEqual(bal(self.org, "1400"), vat)
        self.assertEqual(bal(self.org, "2001"), ap_credit)
        self.assertEqual(bal(self.org, "6700"), expense)
        self.assertEqual(bal(self.org, "2070"), grni)

    def test_receipt_posts_inventory_and_grni_only_no_vat_and_no_bill(self):
        from apps.bills.models import Bill
        self._receive(10)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="po_receipt").count(), 1)
        self.assertFalse(Bill.objects.filter(organisation=self.org, source_purchase_order=self.po).exists())
        self._assert_books(D("1000"), ZERO, ZERO, grni=D("1000"))

    def test_a_failed_receipt_leaves_no_stock_and_no_entry_behind(self):
        from apps.inventory.models import StockItem
        with self.assertRaises(RuntimeError):
            self._receive(10, fail=True)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, "sent")
        self.assertEqual(self.po.grni_value_received, ZERO)
        self.assertFalse(StockItem.objects.filter(organisation=self.org, quantity_on_hand__gt=0).exists())
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).exclude(source_type="").count(), 0)

    def test_retry_after_failed_convert_to_bill_reposts_the_conversion_journal(self):
        from apps.purchases.services import PurchaseService
        with self.patch.object(AccountingService, "post_journal_entry", side_effect=RuntimeError("down")):
            PurchaseService.convert_to_bill(self.po, self.user)
        bill = self._bill()
        self.assertEqual(bill.gl_post_status, "failed")
        ok, err = AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertTrue(ok, err)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="po_convert_to_bill").count(), 1)
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="bill_approved").exists())
        self._assert_books(D("1000"), D("75"), D("1075"))

    def test_second_retry_changes_nothing(self):
        from apps.purchases.services import PurchaseService
        with self.patch.object(AccountingService, "post_journal_entry", side_effect=RuntimeError("down")):
            PurchaseService.convert_to_bill(self.po, self.user)
        bill = self._bill()
        AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="po_convert_to_bill").count(), 1)
        self._assert_books(D("1000"), D("75"), D("1075"))

    def test_retry_of_a_normal_bill_still_posts_the_bill_journal(self):
        from apps.bills.models import Bill
        bill = Bill.objects.create(
            organisation=self.org, supplier=self.supplier, bill_number="B-NORMAL", status=Bill.APPROVED,
            issue_date=date.today(), due_date=date.today(), subtotal=D("1000"), tax_amount=D("75"),
            total_amount=D("1075"), amount_due=D("1075"), created_by=self.user)
        ok, err = AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertTrue(ok, err)
        self.assertTrue(JournalEntry.objects.filter(organisation=self.org, source_type="bill_approved").exists())
        self.assertEqual(bal(self.org, "6700"), D("1000"))
        self.assertEqual(bal(self.org, "1400"), D("75"))


class CogsNotSilentlyDroppedTests(TestCase):
    """Item 3: an unmapped COGS/Inventory account must show up as a GL failure, not a quiet 'posted'."""

    def setUp(self):
        from apps.customers.models import Customer
        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService

        self.user, self.org = _setup("cg_owner@example.com", "CG Org")
        self.customer = Customer.objects.create(organisation=self.org, name="Cust", email="cg@example.com")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.product = Product.objects.create(
            organisation=self.org, sku="CG-1", name="Gadget", product_type="physical",
            selling_price=D("200"), cost_price=D("60"))
        InventoryService.record_movement(
            organisation=self.org, product=self.product, warehouse=self.wh, quantity=D("5"),
            movement_type="purchase_in", unit_cost=D("60"), reference="INIT", created_by=self.user)
        AccountMappingService.get_or_create_mapping(self.org)

    def _sell(self, method="cash"):
        from apps.sales.services import SaleService
        return SaleService.create_sale(
            organisation=self.org, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": self.product.id, "quantity": 1, "unit_price": D("200")}],
            payment_method=method, created_by=self.user)

    def _unmap(self, field):
        # Strict GL mode (the default) refuses the sale up front; the silent
        # drop only ever happened for organisations running without it.
        self.org.strict_gl_mode = False
        self.org.save(update_fields=["strict_gl_mode"])
        m = AccountMapping.objects.get(organisation=self.org)
        setattr(m, field, None)
        m.save()

    def test_sale_with_cogs_mapped_posts_revenue_and_cost(self):
        inv = self._sell()
        inv.refresh_from_db()
        self.assertEqual(inv.gl_post_status, "posted")
        self.assertEqual(bal(self.org, "4001"), D("200"))
        self.assertEqual(bal(self.org, "5001"), D("60"))
        self.assertEqual(bal(self.org, "1200"), D("-60"))

    # 0.4.0 posts a sale (revenue, VAT, cash/AR, cost of sales) as ONE entry, all or nothing
    # (apps.sales.ledger). The earlier "revenue first, cost flagged" two-journal behaviour of
    # the numbers branch is gone: a sale with an unmapped cost account posts NOTHING and is
    # flagged, so the books never carry revenue without its cost.
    def test_unmapped_cogs_posts_nothing_and_flags_the_invoice(self):
        self._unmap("cogs_account")
        inv = self._sell()
        inv.refresh_from_db()
        self.assertEqual(inv.gl_post_status, "not_configured")
        self.assertIn("cogs_account", inv.gl_post_error)
        self.assertEqual(bal(self.org, "4001"), ZERO)       # no revenue without its cost
        self.assertEqual(bal(self.org, "5001"), ZERO)
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type__in=("sale", "sale_cogs")).exists())
        health = AccountingService.get_gl_health(self.org)
        self.assertTrue(any(f["model"] == "invoice" and f["id"] == str(inv.id) for f in health["failures"]))
        self.assertEqual(health["cogs_missing_invoices"], 1)

    def test_unmapped_inventory_account_is_flagged_too(self):
        self._unmap("inventory_account")
        inv = self._sell()
        inv.refresh_from_db()
        self.assertEqual(inv.gl_post_status, "not_configured")
        self.assertIn("inventory_account", inv.gl_post_error)
        self.assertEqual(bal(self.org, "4001"), ZERO)
        self.assertEqual(AccountingService.cogs_missing_count(self.org), 1)

    def test_retry_posts_the_whole_sale_once_the_mapping_is_fixed(self):
        self._unmap("cogs_account")
        inv = self._sell()
        m = AccountMapping.objects.get(organisation=self.org)
        m.cogs_account = acct(self.org, "5001")
        m.save()
        ok, err = AccountingService.retry_gl_post(self.org, "invoice", str(inv.id), self.user)
        self.assertTrue(ok, err)
        inv.refresh_from_db()
        self.assertEqual(inv.gl_post_status, "posted")
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="sale").count(), 1)
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="sale_cogs").exists())
        self.assertEqual(bal(self.org, "4001"), D("200"))
        self.assertEqual(bal(self.org, "5001"), D("60"))
        self.assertEqual(bal(self.org, "1200"), D("-60"))
        self.assertEqual(AccountingService.cogs_missing_count(self.org), 0)
        AccountingService.retry_gl_post(self.org, "invoice", str(inv.id), self.user)   # a second retry changes nothing
        self.assertEqual(bal(self.org, "4001"), D("200"))
        self.assertEqual(bal(self.org, "5001"), D("60"))

    def test_the_cost_lives_inside_the_sale_entry_and_a_retry_never_adds_a_second_one(self):
        inv = self._sell()
        sale = JournalEntry.objects.get(organisation=self.org, source_type="sale")
        self.assertTrue(sale.lines.filter(account__code="5001", debit=D("60")).exists())
        AccountingService.retry_gl_post(self.org, "invoice", str(inv.id), self.user)
        self.assertEqual(bal(self.org, "5001"), D("60"))
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="sale").count(), 1)
        self.assertTrue(AccountingService.sale_cogs_posted(self.org, inv))

    def test_voiding_a_sale_whose_cost_never_posted_does_not_reverse_a_cost(self):
        from apps.sales.services import SaleService
        self._unmap("cogs_account")
        inv = self._sell("credit")
        refunds.submit_void(inv, self.user, "entered_by_mistake", "Entered by mistake")["invoice"]
        self.assertEqual(bal(self.org, "4001"), ZERO)
        self.assertEqual(bal(self.org, "5001"), ZERO)
        self.assertEqual(bal(self.org, "1200"), ZERO)

    def test_voiding_a_normal_sale_reverses_revenue_and_cost(self):
        from apps.sales.services import SaleService
        inv = self._sell("credit")
        refunds.submit_void(inv, self.user, "entered_by_mistake", "Entered by mistake")["invoice"]
        self.assertEqual(bal(self.org, "4001"), ZERO)
        self.assertEqual(bal(self.org, "5001"), ZERO)

    def test_missing_mappings_are_reported_without_blocking(self):
        self.assertEqual(AccountingService.missing_sale_mappings(self.org), [])
        self._unmap("cogs_account")
        self.assertEqual(AccountingService.missing_sale_mappings(self.org), ["cogs_account"])


class AccountDeactivationTests(TestCase):
    """Item 5: deactivating an account must never unbalance the reports."""

    def setUp(self):
        from apps.accounting.tests import _auth_client
        self.user, self.org = _setup("ad_owner@example.com", "AD Org")
        self.client = _auth_client(self.user, self.org)
        self.today = timezone.now().date()
        self.rent = Account.objects.create(
            organisation=self.org, code="6150", name="Site Rent", account_type=AccountType.EXPENSE)
        AccountingService.post_journal_entry(
            self.org, "Rent paid", self.today,
            [(self.rent, D("1000"), ZERO), (acct(self.org, "1001"), ZERO, D("1000"))],
            self.user, ref="R1", source_type="manual", source_ref="r1")

    def _deactivate(self, account):
        return self.client.patch(f"/api/v1/accounting/accounts/{account.id}/", {"is_active": False}, format="json")

    def test_account_with_a_balance_cannot_be_deactivated(self):
        res = self._deactivate(self.rent)
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("This account still has a balance of 1,000.00. Move it first.", str(res.data))
        self.rent.refresh_from_db()
        self.assertTrue(self.rent.is_active)

    def test_zero_balance_unused_account_can_be_deactivated(self):
        spare = Account.objects.create(
            organisation=self.org, code="6160", name="Spare", account_type=AccountType.EXPENSE)
        res = self._deactivate(spare)
        self.assertEqual(res.status_code, 200, res.content[:300])
        spare.refresh_from_db()
        self.assertFalse(spare.is_active)

    def _net_to_zero(self):
        AccountingService.post_journal_entry(
            self.org, "Refund", self.today,
            [(acct(self.org, "1001"), D("1000"), ZERO), (self.rent, ZERO, D("1000"))],
            self.user, ref="R2", source_type="manual", source_ref="r2")

    def test_zero_balance_with_postings_this_year_is_allowed_with_a_warning(self):
        self._net_to_zero()
        res = self._deactivate(self.rent)
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertIn("postings this year", res.data["warning"])
        self.rent.refresh_from_db()
        self.assertFalse(self.rent.is_active)

    def test_no_warning_when_there_were_no_postings_this_year(self):
        spare = Account.objects.create(
            organisation=self.org, code="6160", name="Spare", account_type=AccountType.EXPENSE)
        res = self._deactivate(spare)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("warning", res.data)

    def test_account_used_in_gl_mapping_cannot_be_deactivated(self):
        self._net_to_zero()
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_charges_account = self.rent
        m.save()
        res = self._deactivate(self.rent)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Bank Charges account in GL Mapping", str(res.data))
        self.rent.refresh_from_db()
        self.assertTrue(self.rent.is_active)

    def test_account_that_is_a_product_default_cannot_be_deactivated(self):
        from apps.inventory.models import Product
        self._net_to_zero()
        Product.objects.create(organisation=self.org, sku="AD-1", name="Thing", product_type="physical",
                               selling_price=D("5"), cost_price=D("3"), cogs_account=self.rent)
        res = self._deactivate(self.rent)
        self.assertEqual(res.status_code, 400)
        self.assertIn("1 product(s)", str(res.data))

    def test_account_that_is_an_expense_category_default_cannot_be_deactivated(self):
        from apps.expenses.models import ExpenseCategory
        self._net_to_zero()
        ExpenseCategory.objects.create(organisation=self.org, name="Site costs", account=self.rent)
        res = self._deactivate(self.rent)
        self.assertEqual(res.status_code, 400)
        self.assertIn("expense categor", str(res.data))

    def test_reports_still_balance_and_show_an_inactive_account_that_has_a_balance(self):
        # Force the bad state directly (older data, or a path that bypasses the API).
        Account.objects.filter(id=self.rent.id).update(is_active=False)
        tb = AccountingService.trial_balance(self.org)
        self.assertIn("6150", [r["code"] for r in tb])
        debits = sum(r["balance"] for r in tb if r["type"] in ("asset", "expense", "cogs"))
        credits = sum(r["balance"] for r in tb if r["type"] not in ("asset", "expense", "cogs"))
        self.assertEqual(debits, credits)
        bs = AccountingService.balance_sheet(self.org)
        # Cash is -1000 (credit), the rent expense is 1000: equity falls by 1000.
        self.assertEqual(bs["current_year_earnings"], D("-1000"))
        self.assertEqual(bs["total_assets"], D("-1000"))
        self.assertEqual(bs["total_liabilities"] + bs["total_equity"], D("-1000"))

    def test_account_with_a_balance_cannot_be_deleted(self):
        res = self.client.delete(f"/api/v1/accounting/accounts/{self.rent.id}/")
        self.assertEqual(res.status_code, 400)
        self.assertTrue(Account.objects.filter(id=self.rent.id).exists())


def _force_unbalanced_entry(org, user, debit_account, credit_account, debit, credit):
    """Write an unbalanced posted entry the way bad legacy data could: bypass
    post_journal_entry (which refuses it) by creating a draft and flipping it."""
    je = JournalEntry.objects.create(
        organisation=org, description="Legacy bad entry", entry_date=timezone.now().date(),
        status="draft", created_by=user)
    JournalLine.objects.create(journal_entry=je, account=debit_account, debit=debit, credit=ZERO)
    JournalLine.objects.create(journal_entry=je, account=credit_account, debit=ZERO, credit=credit)
    JournalEntry.objects.filter(id=je.id).update(status="posted")
    return je


class BalanceSheetPlugPresentationTests(TestCase):
    """Item 6: a balance sheet that only adds up because of a plug must say so."""

    def setUp(self):
        self.user, self.org = _setup("pl_owner@example.com", "PL Org")

    def test_clean_ledger_reports_balanced_with_no_plug(self):
        AccountingService.post_journal_entry(
            self.org, "Sale", timezone.now().date(),
            [(acct(self.org, "1001"), D("500"), ZERO), (acct(self.org, "4001"), ZERO, D("500"))],
            self.user, ref="S1", source_type="manual", source_ref="s1")
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"])
        self.assertFalse(bs["ledger_out_of_balance"])
        self.assertEqual(bs["unreconciled_amount"], ZERO)
        self.assertEqual([r for r in bs["equity"] if r.get("is_unreconciled")], [])

    def test_out_of_balance_ledger_is_shown_openly_not_as_take_on_suspense(self):
        # DR cash 1,000 / CR revenue 900: the books are 100 out.
        _force_unbalanced_entry(self.org, self.user, acct(self.org, "1001"), acct(self.org, "4001"),
                                D("1000"), D("900"))
        bs = AccountingService.balance_sheet(self.org)
        self.assertFalse(bs["balanced"])
        self.assertTrue(bs["ledger_out_of_balance"])
        self.assertEqual(bs["unreconciled_amount"], D("100"))
        plug = [r for r in bs["equity"] if r.get("is_unreconciled")]
        self.assertEqual(len(plug), 1)
        self.assertEqual(plug[0]["code"], "DIFF")
        self.assertEqual(plug[0]["name"], "Unreconciled difference (needs review)")
        self.assertEqual(plug[0]["balance"], D("100"))
        # Never disguised as the real opening-balance account.
        self.assertEqual([r for r in bs["equity"] if r.get("code") == "3900" and r.get("is_computed")], [])
        # The sheet still adds up, so the frontend keeps working.
        self.assertEqual(bs["total_assets"], bs["total_liabilities"] + bs["total_equity"])
        for key in ("assets", "liabilities", "equity", "total_assets", "total_liabilities",
                    "total_equity", "current_year_earnings", "as_of"):
            self.assertIn(key, bs)

    def test_api_exposes_the_new_fields(self):
        from apps.accounting.tests import _auth_client
        _force_unbalanced_entry(self.org, self.user, acct(self.org, "1001"), acct(self.org, "4001"),
                                D("1000"), D("900"))
        client = _auth_client(self.user, self.org)
        res = client.get("/api/v1/accounting/accounts/balance_sheet/")
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.data["ledger_out_of_balance"], True)
        self.assertEqual(Decimal(str(res.data["unreconciled_amount"])), D("100"))
        self.assertIs(res.data["balanced"], False)

    def test_gl_health_alerts_on_a_non_zero_plug(self):
        clean = AccountingService.get_gl_health(self.org)["reconciliations"]
        self.assertFalse(clean["ledger_out_of_balance"])
        self.assertTrue(clean["all_reconciled"])
        _force_unbalanced_entry(self.org, self.user, acct(self.org, "1001"), acct(self.org, "4001"),
                                D("1000"), D("900"))
        rec = AccountingService.get_gl_health(self.org)["reconciliations"]
        self.assertTrue(rec["ledger_out_of_balance"])
        self.assertEqual(rec["unreconciled_difference"], D("100"))
        self.assertFalse(rec["all_reconciled"])
        checklist = AccountingService.period_close_checklist(self.org)
        self.assertFalse(checklist["ready"])


class CurrentYearEarningsSplitTests(TestCase):
    """Item 7: current year earnings must not absorb earlier, unclosed years."""

    def setUp(self):
        self.user, self.org = _setup("cy_owner@example.com", "CY Org")

    def _profit(self, amount, on, ref):
        AccountingService.post_journal_entry(
            self.org, f"Sales {ref}", on,
            [(acct(self.org, "1001"), D(amount), ZERO), (acct(self.org, "4001"), ZERO, D(amount))],
            self.user, ref=ref, source_type="manual", source_ref=ref)

    def _equity_line(self, bs, name):
        return next((r for r in bs["equity"] if r["name"] == name), None)

    def test_two_years_split_current_and_prior(self):
        self._profit("400", date(2025, 6, 15), "y25")
        self._profit("300", date(2026, 6, 15), "y26")
        bs = AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        self.assertEqual(bs["current_year_earnings"], D("300"))
        self.assertEqual(bs["prior_years_earnings"], D("400"))
        self.assertEqual(self._equity_line(bs, "Current Year Earnings")["balance"], D("300"))
        self.assertEqual(self._equity_line(bs, "Prior Years Earnings (not yet closed)")["balance"], D("400"))
        # Total equity is what it always was (700), and the sheet still balances.
        self.assertEqual(bs["total_equity"], D("700"))
        self.assertEqual(bs["total_assets"], D("700"))
        self.assertTrue(bs["balanced"])

    def test_as_of_inside_the_first_year_has_no_prior(self):
        self._profit("400", date(2025, 6, 15), "y25")
        self._profit("300", date(2026, 6, 15), "y26")
        bs = AccountingService.balance_sheet(self.org, as_of=date(2025, 12, 31))
        self.assertEqual(bs["current_year_earnings"], D("400"))
        self.assertEqual(bs["prior_years_earnings"], ZERO)
        self.assertEqual(bs["total_equity"], D("400"))

    def test_after_closing_the_prior_year_it_moves_to_retained_earnings(self):
        self._profit("400", date(2025, 6, 15), "y25")
        self._profit("300", date(2026, 6, 15), "y26")
        AccountingService.close_year(self.org, 2025, created_by=self.user)
        bs = AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        self.assertEqual(bs["current_year_earnings"], D("300"))
        self.assertEqual(bs["prior_years_earnings"], ZERO)
        retained = next(r for r in bs["equity"] if r["code"] == "3100")
        self.assertEqual(retained["balance"], D("400"))
        self.assertEqual(bs["total_equity"], D("700"))
        self.assertTrue(bs["balanced"])

    def test_non_calendar_fiscal_year_uses_its_own_start(self):
        from apps.accounting.models import FiscalYear
        FiscalYear.objects.create(organisation=self.org, year=2026,
                                  start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        self._profit("400", date(2026, 3, 10), "pre")      # before 1 July 2026: prior year
        self._profit("300", date(2026, 9, 10), "post")     # inside the fiscal year
        bs = AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        self.assertEqual(bs["current_year_earnings"], D("300"))
        self.assertEqual(bs["prior_years_earnings"], D("400"))
        self.assertEqual(bs["fiscal_year_start"], "2026-07-01")

    def test_losses_and_expenses_split_the_same_way(self):
        AccountingService.post_journal_entry(
            self.org, "Rent 2025", date(2025, 3, 1),
            [(acct(self.org, "6700"), D("150"), ZERO), (acct(self.org, "1001"), ZERO, D("150"))],
            self.user, ref="e25", source_type="manual", source_ref="e25")
        self._profit("500", date(2026, 3, 1), "y26")
        bs = AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        self.assertEqual(bs["prior_years_earnings"], D("-150"))
        self.assertEqual(bs["current_year_earnings"], D("500"))
        self.assertEqual(bs["total_equity"], D("350"))

    def test_api_returns_the_new_key_next_to_the_old_one(self):
        from apps.accounting.tests import _auth_client
        self._profit("400", date(2025, 6, 15), "y25")
        client = _auth_client(self.user, self.org)
        res = client.get("/api/v1/accounting/accounts/balance_sheet/", {"as_of": "2026-12-31"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Decimal(str(res.data["prior_years_earnings"])), D("400"))
        self.assertEqual(Decimal(str(res.data["current_year_earnings"])), ZERO)


class ReverseJournalEntryGuardTests(TestCase):
    """reverse_journal_entry: period lock inside, and no double reversal."""

    def setUp(self):
        self.user, self.org = _setup("rv_owner@example.com", "RV Org")
        self.today = timezone.now().date()
        self.entry = AccountingService.post_journal_entry(
            self.org, "Sale", self.today,
            [(acct(self.org, "1001"), D("100"), ZERO), (acct(self.org, "4001"), ZERO, D("100"))],
            self.user, ref="RV1", source_type="manual", source_ref="rv1")

    def test_reversing_twice_returns_the_same_reversal(self):
        first = AccountingService.reverse_journal_entry(self.entry, actor=self.user)
        second = AccountingService.reverse_journal_entry(self.entry, actor=self.user)
        self.assertEqual(first.id, second.id)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="reversal").count(), 1)
        self.assertEqual(bal(self.org, "4001"), ZERO)

    def test_reversal_into_a_locked_period_is_refused(self):
        FinancialPeriod.objects.create(organisation=self.org, year=self.today.year,
                                       month=self.today.month, is_locked=True)
        with self.assertRaises(PeriodLockedError):
            AccountingService.reverse_journal_entry(self.entry, actor=self.user)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="reversal").count(), 0)

    def test_reversal_can_be_dated_to_the_original_entry(self):
        old = AccountingService.post_journal_entry(
            self.org, "Old", date(2024, 2, 5),
            [(acct(self.org, "1001"), D("40"), ZERO), (acct(self.org, "4001"), ZERO, D("40"))],
            self.user, ref="RV2", source_type="manual", source_ref="rv2")
        rev = AccountingService.reverse_journal_entry(old, actor=self.user, entry_date=old.entry_date)
        self.assertEqual(rev.entry_date, date(2024, 2, 5))


class BalanceSheetQueryCountTests(TestCase):
    """A5: the reports read the ledger in one grouped query, with the same numbers."""

    def setUp(self):
        self.user, self.org = _setup("qc_owner@example.com", "QC Org")
        for i, (code, amt) in enumerate((("4001", 700), ("6700", 200), ("5001", 100))):
            if code == "4001":
                lines = [(acct(self.org, "1001"), D(amt), ZERO), (acct(self.org, code), ZERO, D(amt))]
            else:
                lines = [(acct(self.org, code), D(amt), ZERO), (acct(self.org, "1001"), ZERO, D(amt))]
            AccountingService.post_journal_entry(self.org, f"E{i}", date(2025 + (i % 2), 5, 5), lines,
                                                 self.user, ref=f"E{i}", source_type="manual", source_ref=f"q{i}")

    def test_grouped_balances_equal_the_per_account_balances(self):
        accounts = list(Account.all_objects.filter(organisation=self.org))
        got = AccountingService._ledger_balances(self.org, accounts, as_of=date(2026, 12, 31),
                                                 prior_end=date(2025, 12, 31))
        for a in accounts:
            self.assertEqual(got[a.id][0], AccountingService._ledger_balance(a, as_of=date(2026, 12, 31)))
            self.assertEqual(got[a.id][1], AccountingService._ledger_balance(a, as_of=date(2025, 12, 31)))

    def test_balance_sheet_uses_a_constant_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        n_accounts = Account.all_objects.filter(organisation=self.org).count()
        self.assertGreater(n_accounts, 30)
        self.assertLess(len(ctx), 15)       # was ~1 + 2 to 3 per account

    def test_numbers_are_the_expected_ones(self):
        bs = AccountingService.balance_sheet(self.org, as_of=date(2026, 12, 31))
        # 2025: income 700 (i=0, year 2025) and cogs 100 (i=2, 2025); 2026: expense 200 (i=1)
        self.assertEqual(bs["prior_years_earnings"], D("600"))
        self.assertEqual(bs["current_year_earnings"], D("-200"))
        self.assertEqual(bs["total_equity"], D("400"))
        self.assertTrue(bs["balanced"])


class CloseYearFollowsFiscalYearTests(TestCase):
    """A7: close_year uses the FiscalYear end date and refuses to guess."""

    def setUp(self):
        self.user, self.org = _setup("cl_owner@example.com", "CL Org")

    def _profit(self, amount, on, ref):
        AccountingService.post_journal_entry(
            self.org, f"Sales {ref}", on,
            [(acct(self.org, "1001"), D(amount), ZERO), (acct(self.org, "4001"), ZERO, D(amount))],
            self.user, ref=ref, source_type="manual", source_ref=ref)

    def test_calendar_org_without_records_is_unchanged(self):
        self._profit("400", date(2025, 6, 1), "a")
        res = AccountingService.close_year(self.org, 2025, created_by=self.user)
        self.assertEqual(res["entry"].entry_date, date(2025, 12, 31))
        self.assertEqual(res["net_profit"], D("400"))

    def test_april_march_org_without_a_record_is_refused(self):
        from apps.accounting.models import FiscalYear
        FiscalYear.objects.create(organisation=self.org, year=2025,
                                  start_date=date(2025, 4, 1), end_date=date(2026, 3, 31))
        self._profit("400", date(2025, 6, 1), "a")
        with self.assertRaises(ValueError) as cm:
            AccountingService.close_year(self.org, 2026, created_by=self.user)
        self.assertIn("1 January to 31 December", str(cm.exception))
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="year_end_close").exists())

    def test_april_march_org_with_a_record_closes_at_31_march(self):
        from apps.accounting.models import FiscalYear
        FiscalYear.objects.create(organisation=self.org, year=2025,
                                  start_date=date(2025, 4, 1), end_date=date(2026, 3, 31))
        self._profit("400", date(2025, 6, 1), "a")
        self._profit("300", date(2026, 5, 1), "b")        # next fiscal year: must stay open
        res = AccountingService.close_year(self.org, 2025, created_by=self.user)
        self.assertEqual(res["entry"].entry_date, date(2026, 3, 31))
        self.assertEqual(res["net_profit"], D("400"))
        self.assertEqual(AccountingService._ledger_balance(acct(self.org, "4001"), as_of=date(2026, 3, 31)), ZERO)
        self.assertEqual(AccountingService._ledger_balance(acct(self.org, "4001")), D("300"))

    def test_closing_two_years_in_a_row_does_not_count_the_first_year_twice(self):
        self._profit("400", date(2024, 6, 1), "a")
        self._profit("300", date(2025, 6, 1), "b")
        AccountingService.close_year(self.org, 2024, created_by=self.user)
        res = AccountingService.close_year(self.org, 2025, created_by=self.user)
        self.assertEqual(res["net_profit"], D("300"))
        self.assertEqual(bal(self.org, "3100"), D("700"))


class StockedBillLineTests(TestCase):
    """B1: a manual bill line for a stocked product goes to Inventory and receives the stock."""

    def setUp(self):
        from apps.inventory.models import Product, Warehouse
        from apps.suppliers.models import Supplier
        self.user, self.org = _setup("sb_owner@example.com", "SB Org")
        self.supplier = Supplier.objects.create(organisation=self.org, name="Wholesaler", vat_registered="yes")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.widget = Product.objects.create(
            organisation=self.org, sku="W-1", name="Widget", product_type="physical",
            selling_price=D("150"), cost_price=D("100"))
        self.consult = Product.objects.create(
            organisation=self.org, sku="S-1", name="Delivery service", product_type="service",
            selling_price=D("50"), cost_price=D("0"))

    def _bill(self, items, tax="75", status="approved"):
        from apps.bills.services import BillService
        return BillService.create_bill(
            {"supplier": self.supplier, "folder": None, "issue_date": timezone.now().date(),
             "due_date": timezone.now().date(), "reference": "", "tax_amount": D(tax),
             "notes": "", "status": status},
            items, self.org, self.user)

    def _stock(self, product=None):
        from apps.inventory.models import StockItem
        si = StockItem.objects.filter(organisation=self.org, product=product or self.widget).first()
        return si.quantity_on_hand if si else ZERO

    def test_trader_scenario_buy_10_sell_10_profit_500(self):
        from apps.customers.models import Customer
        from apps.sales.services import SaleService
        bill = self._bill([{"description": "Widgets", "quantity": D("10"), "unit_cost": D("100"),
                            "product_id": self.widget.id}])
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "posted")
        self.assertEqual(bal(self.org, "1200"), D("1000"))        # DR Inventory
        self.assertEqual(bal(self.org, "1400"), D("75"))          # DR Input VAT
        self.assertEqual(bal(self.org, "2001"), D("1075"))        # CR AP
        self.assertEqual(bal(self.org, "6700"), ZERO)             # no Other Expenses charge
        self.assertEqual(self._stock(), D("10"))

        cust = Customer.objects.create(organisation=self.org, name="Buyer", email="b@example.com")
        SaleService.create_sale(
            organisation=self.org, customer=cust, warehouse=self.wh,
            items=[{"product_id": self.widget.id, "quantity": 10, "unit_price": D("150")}],
            payment_method="cash", created_by=self.user)
        self.assertEqual(bal(self.org, "5001"), D("1000"))        # COGS once
        self.assertEqual(bal(self.org, "1200"), ZERO)             # Inventory back to 0
        self.assertEqual(self._stock(), ZERO)
        # Revenue 1,500 (no VAT on this sale) less COGS 1,000 = profit 500.
        self.assertEqual(bal(self.org, "4001") - bal(self.org, "5001") - bal(self.org, "6700"), D("500"))
        # 0.4.0: the cost sits inside the one sale entry, not in a journal of its own
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="sale_cogs").count(), 0)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="sale").count(), 1)

    def test_service_and_unlinked_lines_stay_expensed_and_mixed_bill_splits_by_line(self):
        self._bill([
            {"description": "Widgets", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.widget.id},
            {"description": "Delivery", "quantity": D("1"), "unit_cost": D("200"), "product_id": self.consult.id},
            {"description": "Tea", "quantity": D("1"), "unit_cost": D("300")},
        ], tax="0")
        self.assertEqual(bal(self.org, "1200"), D("1000"))
        self.assertEqual(bal(self.org, "6700"), D("500"))
        self.assertEqual(bal(self.org, "2001"), D("1500"))
        self.assertEqual(self._stock(), D("10"))
        self.assertEqual(self._stock(self.consult), ZERO)

    def test_product_own_inventory_account_is_used(self):
        stock_acct = Account.objects.create(organisation=self.org, code="1220", name="Widget stock",
                                            account_type=AccountType.ASSET)
        self.widget.inventory_account = stock_acct
        self.widget.save()
        self._bill([{"description": "Widgets", "quantity": D("4"), "unit_cost": D("100"),
                     "product_id": self.widget.id}], tax="0")
        self.assertEqual(AccountingService._ledger_balance(stock_acct), D("400"))
        self.assertEqual(bal(self.org, "1200"), ZERO)

    def test_bill_from_a_purchase_order_never_receives_stock_again(self):
        from apps.bills.models import Bill, BillItem
        from apps.purchases.models import PurchaseOrder
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.supplier, warehouse=self.wh, po_number="PO-SB-1",
            order_date=timezone.now().date(), status=PurchaseOrder.Status.SENT, created_by=self.user)
        bill = Bill.objects.create(
            organisation=self.org, supplier=self.supplier, bill_number="B-PO-SB", status=Bill.APPROVED,
            issue_date=timezone.now().date(), due_date=timezone.now().date(), subtotal=D("1000"),
            total_amount=D("1000"), amount_due=D("1000"), source_purchase_order=po, created_by=self.user)
        BillItem.objects.create(organisation=self.org, bill=bill, description="x", quantity=D("10"),
                                unit_cost=D("100"), line_total=D("1000"), product=self.widget)
        AccountingService.post_bill_approved_journal(self.org, bill, self.user)
        self.assertEqual(self._stock(), ZERO)
        self.assertEqual(bal(self.org, "1200"), ZERO)

    def test_no_warehouse_flags_the_bill_and_retry_receives_the_stock_once(self):
        from apps.inventory.models import Warehouse
        Warehouse.objects.filter(organisation=self.org).delete()
        bill = self._bill([{"description": "Widgets", "quantity": D("10"), "unit_cost": D("100"),
                            "product_id": self.widget.id}])
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "failed")
        self.assertIn("warehouse", bill.gl_post_error)
        self.assertEqual(bal(self.org, "1200"), ZERO)             # nothing half-posted
        Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        ok, err = AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertTrue(ok, err)
        self.assertEqual(self._stock(), D("10"))
        self.assertEqual(bal(self.org, "1200"), D("1000"))
        AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertEqual(self._stock(), D("10"))
        self.assertEqual(bal(self.org, "1200"), D("1000"))

    def test_api_accepts_a_product_and_refuses_a_product_of_another_organisation(self):
        from apps.accounting.tests import _auth_client
        from apps.inventory.models import Product
        other_user, other = _setup("sb2_owner@example.com", "SB Org 2")
        foreign = Product.objects.create(organisation=other, sku="F-1", name="Theirs", product_type="physical",
                                         selling_price=D("5"), cost_price=D("3"))
        client = _auth_client(self.user, self.org)
        today = str(timezone.now().date())
        payload = {"supplier": str(self.supplier.id), "issue_date": today, "due_date": today,
                   "tax_amount": "0", "status": "draft",
                   "items": [{"description": "W", "quantity": "2", "unit_cost": "100",
                              "product_id": str(self.widget.id)}]}
        res = client.post("/api/v1/bills/", payload, format="json")
        self.assertEqual(res.status_code, 201, res.content[:300])
        self.assertEqual(str(res.data["items"][0]["product"]), str(self.widget.id))
        payload["items"][0]["product_id"] = str(foreign.id)
        res = client.post("/api/v1/bills/", payload, format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])


class StockAdjustmentGLTests(TestCase):
    """B2: stock counts, write-offs and found stock reach the ledger."""

    def setUp(self):
        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService
        self.user, self.org = _setup("sa_owner@example.com", "SA Org")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.wh2 = Warehouse.objects.create(organisation=self.org, name="Second")
        self.product = Product.objects.create(
            organisation=self.org, sku="A-1", name="Gadget", product_type="physical",
            selling_price=D("150"), cost_price=D("100"))
        # Stock bought through a bill: 10 x 100 into Inventory (ledger 1,000).
        from apps.bills.services import BillService
        from apps.suppliers.models import Supplier
        sup = Supplier.objects.create(organisation=self.org, name="Sup")
        BillService.create_bill(
            {"supplier": sup, "folder": None, "issue_date": timezone.now().date(),
             "due_date": timezone.now().date(), "reference": "", "tax_amount": ZERO,
             "notes": "", "status": "approved"},
            [{"description": "G", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.product.id}],
            self.org, self.user)
        self.svc = InventoryService

    def _adjust(self, qty, reason="Stock count"):
        return self.svc.adjust_stock(self.org, self.product, self.wh, D(qty), reason, self.user)

    def test_loss_debits_shrinkage_and_credits_inventory(self):
        m = self._adjust("-2", "Damaged")
        self.assertEqual(bal(self.org, "5100"), D("200"))
        self.assertEqual(bal(self.org, "1200"), D("800"))
        je = JournalEntry.objects.get(organisation=self.org, source_type="stock_adjustment", source_ref=str(m.id))
        self.assertIn("Damaged", je.description)
        self.assertEqual(sum(l.debit for l in je.lines.all()), sum(l.credit for l in je.lines.all()))

    def test_gain_debits_inventory_and_credits_the_same_account(self):
        self._adjust("-2")
        self._adjust("1")
        self.assertEqual(bal(self.org, "5100"), D("100"))      # net loss 1 unit
        self.assertEqual(bal(self.org, "1200"), D("900"))

    def test_inventory_reconciliation_agrees_after_adjustments(self):
        self._adjust("-3")
        self._adjust("1")
        rec = AccountingService.gl_health_reconciliations(self.org)
        inv = next(s for s in rec["subledgers"] if s["name"] == "Inventory")
        self.assertEqual(inv["control"], D("800"))
        self.assertEqual(inv["subledger"], D("800"))
        self.assertTrue(inv["reconciled"])

    def test_adjustment_is_posted_once_even_if_posted_again(self):
        m = self._adjust("-2")
        AccountingService.post_stock_adjustment_journal(self.org, m, self.user)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="stock_adjustment").count(), 1)
        self.assertEqual(bal(self.org, "5100"), D("200"))

    def test_transfers_post_nothing(self):
        before = JournalEntry.objects.filter(organisation=self.org).count()
        self.svc.transfer_stock(self.org, self.product, self.wh, self.wh2, D("4"), "move", self.user)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), before)
        self.assertEqual(bal(self.org, "1200"), D("1000"))

    def test_opening_stock_is_not_double_posted(self):
        from apps.inventory.models import Product
        p2 = Product.objects.create(organisation=self.org, sku="O-1", name="Opening", product_type="physical",
                                    selling_price=D("20"), cost_price=D("10"))
        AccountingService.set_item_opening_balance(
            self.org, p2, self.wh, D("5"), date.today(), unit_cost=D("10"), created_by=self.user)
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="stock_adjustment").exists())

    def test_locked_period_does_not_block_the_count_but_shows_in_gl_health_and_retries(self):
        today = timezone.now().date()
        lock = FinancialPeriod.objects.create(organisation=self.org, year=today.year, month=today.month,
                                              is_locked=True)
        lock.is_locked = False
        lock.save()
        with patch.object(AccountingService, "post_stock_adjustment_journal"):
            m = self._adjust("-2")                               # a count that missed the ledger
        lock.is_locked = True
        lock.save()
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, source_type="stock_adjustment").exists())
        health = AccountingService.get_gl_health(self.org)
        self.assertTrue(any(f["model"] == "stock_adjustment" and f["id"] == str(m.id) for f in health["failures"]))
        ok, err = AccountingService.retry_gl_post(self.org, "stock_adjustment", str(m.id), self.user)
        self.assertFalse(ok)
        lock.is_locked = False
        lock.save()
        ok, err = AccountingService.retry_gl_post(self.org, "stock_adjustment", str(m.id), self.user)
        self.assertTrue(ok, err)
        self.assertEqual(bal(self.org, "5100"), D("200"))
        health = AccountingService.get_gl_health(self.org)
        self.assertFalse(any(f["model"] == "stock_adjustment" for f in health["failures"]))

    def test_api_adjust_posts_the_journal(self):
        from apps.accounting.tests import _auth_client
        client = _auth_client(self.user, self.org)
        res = client.post("/api/v1/inventory/movements/adjust/", {
            "product_id": str(self.product.id), "warehouse_id": str(self.wh.id),
            "quantity": "-1", "reason": "Shrinkage"}, format="json")
        self.assertEqual(res.status_code, 201, res.content[:300])
        self.assertEqual(bal(self.org, "5100"), D("100"))

    def _purchase_return(self):
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.purchases.services import PurchaseReturnService, PurchaseService
        from apps.suppliers.models import Supplier
        today = timezone.now().date()
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=Supplier.objects.filter(organisation=self.org).first(),
            warehouse=self.wh, po_number="PO-PR-1", order_date=today,
            status=PurchaseOrder.Status.SENT, subtotal=D("500"), total_amount=D("500"), created_by=self.user)
        item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=po, product=self.product,
            quantity_ordered=D("5"), unit_cost=D("100"), line_total=D("500"))
        PurchaseService.receive_purchase_order(
            po, [{"item_id": str(item.id), "quantity_received": D("5")}], self.user)
        pret = PurchaseReturnService.process_return(
            self.org, po, [{"product_id": str(self.product.id), "quantity": "1"}], created_by=self.user)
        from apps.inventory.models import StockMovement
        move = StockMovement.objects.get(organisation=self.org, reference=pret.return_number)
        return pret, move

    def test_purchase_returns_are_not_listed_as_missing_from_the_ledger(self):
        pret, move = self._purchase_return()
        self.assertEqual(move.movement_type, "adjustment_out")
        # The return posted its own journal.
        self.assertTrue(JournalEntry.objects.filter(
            organisation=self.org, source_type="purchase_return", source_ref=str(pret.id)).exists())
        self.assertNotIn(move.id, [m.id for m in AccountingService.unposted_stock_adjustments(self.org)])
        health = AccountingService.get_gl_health(self.org)
        self.assertFalse(any(f["model"] == "stock_adjustment" and f["id"] == str(move.id)
                             for f in health["failures"]))

    def test_retrying_a_purchase_return_move_as_an_adjustment_is_refused(self):
        pret, move = self._purchase_return()
        before = JournalEntry.objects.filter(organisation=self.org).count()
        ok, err = AccountingService.retry_gl_post(self.org, "stock_adjustment", str(move.id), self.user)
        self.assertFalse(ok)
        self.assertIn("purchase return", err)
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org).count(), before)

    def test_a_real_unposted_adjustment_is_still_listed_next_to_a_purchase_return(self):
        pret, move = self._purchase_return()
        with patch.object(AccountingService, "post_stock_adjustment_journal"):
            real = self._adjust("-1")
        ids = [m.id for m in AccountingService.unposted_stock_adjustments(self.org)]
        self.assertIn(real.id, ids)
        self.assertNotIn(move.id, ids)

    def test_another_organisations_adjustments_never_appear(self):
        other_user, other = _setup("sa2_owner@example.com", "SA Org 2")
        self._adjust("-1")
        self.assertEqual(AccountingService.unposted_stock_adjustments(other), [])
