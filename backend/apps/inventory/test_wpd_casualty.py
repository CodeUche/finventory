"""
Work package D: casualty losses. Accountant ruling section 7, as written:

    "Entry: DR Casualty losses 500,000, CR Inventory 500,000. Manager approval, a
     note, and an attachment (police/fire report)."

The reason code decides the account, not the amount: fire / theft / flood go to
Casualty and Other Losses (its own line on the Profit & Loss); counting differences
and normal wastage stay in Inventory Shrinkage.
"""

from datetime import date
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounting import foundation_accounts as fa
from apps.accounting.models import JournalEntry, JournalLine
from apps.accounting.services import AccountingService, AccountMappingService
from apps.authentication.models import User
from apps.inventory.models import Product, StockMovement, Warehouse
from apps.inventory.services import InventoryService
from apps.reports.services import ReportService
from apps.sales.test_new_sale_and_invoice import _client, _user
from apps.tenancy.models import Membership, ModulePermission
from apps.tenancy.services import OrganisationService

D = Decimal
Z = D("0")
ADJ = "/api/v1/inventory/movements/adjust/"


def report():
    return SimpleUploadedFile("fire-report.pdf", b"%PDF-1.4 fire brigade report", content_type="application/pdf")


class CasualtyBase(TestCase):
    def setUp(self):
        self.user = _user("cas_owner@example.com")
        self.org = OrganisationService.create_organisation(
            name="Casualty Org", owner=self.user, extra={"currency": "NGN", "country": "NG"})
        self.api = _client(self.user, self.org)
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.product = Product.objects.create(
            organisation=self.org, sku="P1", name="Cooking oil", product_type="physical",
            cost_price=500, selling_price=800, unit_of_measure="unit")
        InventoryService.record_movement(
            organisation=self.org, product=self.product, warehouse=self.wh, quantity=D("2000"),
            movement_type="purchase_in", unit_cost=D("500"), created_by=self.user)

    def adjust(self, client=None, **over):
        body = {"product_id": str(self.product.id), "warehouse_id": str(self.wh.id),
                "quantity": "-1000", "reason": "Warehouse fire on 24 Nov, fire service report attached",
                "reason_code": "fire", "attachment": report()}
        body.update({k: v for k, v in over.items() if v is not None})
        for k, v in list(body.items()):
            if k in over and over[k] is None:
                body.pop(k, None)
        return (client or self.api).post(ADJ, body, format="multipart")

    def acct_balance(self, account):
        rows = JournalLine.objects.filter(account=account, journal_entry__organisation=self.org)
        return sum((r.debit - r.credit for r in rows), Z)

    def adjustment_entry(self, movement_id):
        return JournalEntry.objects.get(organisation=self.org, source_type="stock_adjustment", source_ref=str(movement_id))

    def staff_client(self, role):
        user = _user(f"{role}_{User.objects.count()}@example.com")
        m = Membership.objects.create(user=user, organisation=self.org, role=role, is_active=True)
        ModulePermission.objects.create(membership=m, module="inventory", access_level="edit")
        return _client(user, self.org)


class CasualtyAccountantExampleTests(CasualtyBase):
    def test_fire_500000_dr_casualty_losses_cr_inventory(self):
        res = self.adjust()
        self.assertEqual(res.status_code, 201, res.data)
        e = self.adjustment_entry(res.data["id"])
        by_account = {l.account_id: (l.debit, l.credit) for l in e.lines.all()}
        casualty = fa.casualty_loss_account(self.org)
        inventory = AccountMappingService.resolve(self.org, "inventory_account")
        self.assertEqual(by_account[casualty.id], (D("500000"), Z))
        self.assertEqual(by_account[inventory.id], (Z, D("500000")))
        self.assertEqual(len(by_account), 2)
        self.assertEqual(e.source_type, "stock_adjustment")
        # it never touched shrinkage
        shrink = AccountingService._get_or_create_account(self.org, "5100", "Inventory Shrinkage and Adjustments", "cogs")
        self.assertEqual(self.acct_balance(shrink), Z)

    def test_the_movement_keeps_the_reason_the_approver_and_the_report(self):
        res = self.adjust()
        m = StockMovement.objects.get(id=res.data["id"])
        self.assertEqual((m.reason_code, m.approved_by_id), ("fire", self.user.id))
        self.assertTrue(m.attachment)
        self.assertTrue(res.data["has_attachment"])
        self.assertEqual(res.data["reason_code"], "fire")

    def test_the_profit_and_loss_shows_its_own_casualty_line(self):
        self.adjust()
        pnl = ReportService.profit_and_loss(self.org, date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual(pnl["casualty_and_other_losses"], D("500000"))
        # outside cost of sales (shrinkage) and outside operating expenses
        self.assertEqual(pnl["cost_of_sales_breakdown"]["inventory_shrinkage_and_adjustments"], Z)
        self.assertEqual(pnl["operating_expenses"], Z)
        self.assertEqual(pnl["net_profit"], D("-500000"))

    def test_theft_and_flood_also_go_to_casualty(self):
        for code in ("theft", "flood", "other_casualty"):
            res = self.adjust(quantity="-10", reason_code=code)
            self.assertEqual(res.status_code, 201, (code, res.data))
        casualty = fa.casualty_loss_account(self.org)
        self.assertEqual(self.acct_balance(casualty), D("15000"))


class ShrinkageStaysShrinkageTests(CasualtyBase):
    def test_counting_difference_and_normal_wastage_stay_in_shrinkage(self):
        for code in ("counting_difference", "normal_wastage", "expiry_spoilage"):
            res = self.adjust(quantity="-10", reason_code=code, reason="count was short", attachment=None)
            self.assertEqual(res.status_code, 201, (code, res.data))
            e = self.adjustment_entry(res.data["id"])
            names = [l.account.name for l in e.lines.select_related("account") if l.debit > 0]
            self.assertEqual(names, ["Inventory Shrinkage and Adjustments"])
        self.assertEqual(self.acct_balance(fa.casualty_loss_account(self.org)), Z)

    def test_no_reason_code_behaves_exactly_as_before(self):
        res = self.adjust(quantity="-10", reason_code=None, reason="old style", attachment=None)
        self.assertEqual(res.status_code, 201, res.data)
        e = self.adjustment_entry(res.data["id"])
        self.assertEqual([l.account.name for l in e.lines.select_related("account") if l.debit > 0],
                         ["Inventory Shrinkage and Adjustments"])

    def test_a_gain_with_a_counting_reason_is_shrinkage_side(self):
        res = self.adjust(quantity="5", reason_code="found_stock", reason="found behind shelf", attachment=None)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.acct_balance(fa.casualty_loss_account(self.org)), Z)


class CasualtyControlTests(CasualtyBase):
    def test_no_attachment_is_refused_and_nothing_moves(self):
        res = self.adjust(attachment=None)
        self.assertEqual(res.status_code, 422)
        self.assertIn("report", res.data["error"])
        self.assertEqual(StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count(), 0)
        self.assertEqual(self.acct_balance(fa.casualty_loss_account(self.org)), Z)

    def test_a_note_that_says_nothing_is_refused(self):
        res = self.adjust(reason="fire")
        self.assertEqual(res.status_code, 422)
        self.assertIn("10 characters", res.data["error"])

    def test_a_casualty_loss_cannot_add_stock(self):
        res = self.adjust(quantity="5")
        self.assertEqual(res.status_code, 422)

    def test_an_unknown_reason_is_refused(self):
        res = self.adjust(reason_code="aliens")
        self.assertEqual(res.status_code, 422)

    def test_the_wrong_file_type_is_refused(self):
        bad = SimpleUploadedFile("run.exe", b"MZ", content_type="application/octet-stream")
        res = self.adjust(attachment=bad)
        self.assertEqual(res.status_code, 400)

    def test_staff_cannot_adjust_stock(self):
        for role in ("staff", "accountant"):
            res = self.adjust(client=self.staff_client(role))
            self.assertEqual(res.status_code, 403, role)
        self.assertEqual(StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count(), 0)

    def test_a_manager_cannot_approve_their_own_casualty_write_off(self):
        # Security F6: it waits for a different owner or admin (see test_security_043_writeoff.py).
        res = self.adjust(client=self.staff_client("manager"))
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count(), 0)

    def test_another_organisations_product_is_not_found(self):
        other = _user("cas_other@example.com")
        org_b = OrganisationService.create_organisation(name="Other", owner=other, extra={"currency": "NGN", "country": "NG"})
        res = self.adjust(client=_client(other, org_b))
        self.assertEqual(res.status_code, 404)
        self.assertEqual(StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count(), 0)

    def test_the_reason_list_for_the_screen(self):
        res = self.api.get("/api/v1/inventory/movements/reasons/")
        self.assertEqual(res.status_code, 200)
        by = {r["code"]: r for r in res.data["results"]}
        self.assertTrue(by["fire"]["casualty"] and by["theft"]["casualty"] and by["flood"]["casualty"])
        self.assertFalse(by["counting_difference"]["casualty"])
        self.assertFalse(by["expiry_spoilage"]["casualty"])

    def test_unauthenticated_cannot_adjust(self):
        self.assertIn(APIClient().post(ADJ, {}, format="json").status_code, (401, 403))

    def test_the_stock_leaves_the_shelf(self):
        self.adjust()
        from apps.inventory.models import StockItem
        self.assertEqual(StockItem.objects.get(organisation=self.org, product=self.product).quantity_on_hand, D("1000"))


class ShrinkageWarningTests(CasualtyBase):
    def book_sales(self, amount):
        revenue = AccountMappingService.resolve(self.org, "revenue_account")
        cash = AccountMappingService.resolve(self.org, "cash_account")
        AccountingService.post_journal_entry(
            self.org, "sales", date.today(), [(cash, D(amount), Z), (revenue, Z, D(amount))], self.user,
            source_type="sale", source_ref="warn-1")

    def test_unusually_high_shrinkage_warns_but_still_records(self):
        self.book_sales("100000")
        res = self.adjust(quantity="-60", reason_code="counting_difference", reason="big count gap", attachment=None)
        self.assertEqual(res.status_code, 201)
        w = res.data["shrinkage_warning"]
        self.assertEqual(w["percent_of_sales"], "30.0")
        self.assertIn("30.0% of your sales", w["message"])

    def test_normal_shrinkage_does_not_warn(self):
        self.book_sales("1000000")
        res = self.adjust(quantity="-10", reason_code="counting_difference", reason="small gap", attachment=None)
        self.assertNotIn("shrinkage_warning", res.data)

    def test_a_casualty_loss_does_not_count_toward_the_shrinkage_warning(self):
        self.book_sales("100000")
        res = self.adjust()
        self.assertEqual(res.status_code, 201)
        self.assertNotIn("shrinkage_warning", res.data)

    def test_small_amounts_never_nag(self):
        self.book_sales("100")
        res = self.adjust(quantity="-2", reason_code="counting_difference", reason="tiny", attachment=None)
        self.assertNotIn("shrinkage_warning", res.data)
