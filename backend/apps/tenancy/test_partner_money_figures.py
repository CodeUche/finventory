"""
The money figures on the partner screens.

  Net sales this month   excl. VAT, after returns: the client's own ledger Profit & Loss
  Customers owe          incl. VAT, as of today: the same figure as AR Aging
  Overdue invoices       open invoices past their due date, whatever their status says

Run through the real URL; on PostgreSQL the request runs as the restricted role.
"""
from datetime import timedelta
from decimal import Decimal

from django.test import tag
from django.utils import timezone

from apps.core.middleware import SENTINEL, _set_org
from apps.customers.models import Customer
from apps.inventory.models import Product, Warehouse
from apps.reports.services import ReportService
from apps.sales.models import Invoice
from apps.sales.services import SaleService
from apps.tax.models import TaxClass
from apps.tenancy.models import Membership, ModulePermission, Organisation
from apps.tenancy.test_partner_screens_under_rls import T, Base

D = Decimal


@tag("rls")
class PartnerMoneyFigures(Base):
    def setUp(self):
        super().setUp()
        self.owner_c = self.owner_a
        _set_org(SENTINEL)
        # a client with no sales of its own yet
        from apps.tenancy.test_partner_screens_under_rls import make_org
        self.c = make_org("Client C", self.owner_c)
        _set_org(str(self.c.id))
        vat = TaxClass.objects.create(organisation=self.c, name="VAT 7.5", rate=D("7.5"))
        self.wh = Warehouse.objects.create(organisation=self.c, name="W", is_default=True)
        self.item = Product.objects.create(
            organisation=self.c, sku="SV", name="Service", product_type="service",
            cost_price=0, selling_price=1000, is_taxable=True, tax_class=vat,
        )
        self.customer = Customer.objects.create(organisation=self.c, code="C1", name="Buyer")
        _set_org(SENTINEL)
        self.link(self.c)
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)

    # ── helpers ─────────────────────────────────────────────────────────────
    def sell(self, price="1000", method="credit", paid="0", qty=1, **kwargs):
        _set_org(str(self.c.id))
        inv = SaleService.create_sale(
            organisation=self.c, created_by=self.owner_c, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(self.item.id), "quantity": qty, "unit_price": D(price)}],
            payment_method=method, amount_paid=D(paid), **kwargs)
        _set_org(SENTINEL)
        return inv

    def give_back(self, inv, qty=1, method="account"):
        _set_org(str(self.c.id))
        SaleService.process_return(
            organisation=self.c, invoice=inv, reason="other", notes="", processed_by=self.owner_c,
            refund_method=method, items=[{"sale_item_id": str(inv.items.get().id), "quantity_returned": qty}])
        _set_org(SENTINEL)

    def figures(self):
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual(res.status_code, 200, res.data)
        self.data = res.data
        return next(c for c in res.data["clients"] if c["org_name"] == "Client C")

    def check(self, net, owed, overdue):
        row = self.figures()
        self.assertEqual(
            (row["revenue_this_month"], row["outstanding_balance"], row["overdue_count"]),
            (float(net), float(owed), overdue))
        _set_org(str(self.c.id))
        aging = ReportService.ar_aging(self.c)["total_outstanding"]
        _set_org(SENTINEL)
        self.assertEqual(aging, D(owed), "AR Aging")
        totals = self.data["totals"]
        self.assertEqual((totals["total_revenue"], totals["total_outstanding"]), (float(net), float(owed)))
        return row

    # ── the accountant's cases ──────────────────────────────────────────────
    def test_1_half_returned_to_account(self):
        inv = self.sell(price="500", qty=2, due_date=self.yesterday)
        self.give_back(inv)
        self.check("500", "537.50", 1)

    def test_2_unpaid_confirmed_sale_not_yet_due(self):
        self.sell(price="2000", method="cash", due_date=self.today + timedelta(days=7))
        self.check("2000", "2150", 0)

    def test_3_credit_sale_past_due(self):
        self.sell(due_date=self.yesterday)
        self.check("1000", "1075", 1)

    def test_4_cash_sale_fully_returned_for_cash(self):
        inv = self.sell(method="cash", paid="1075")
        self.give_back(inv, method="cash")
        self.check("0", "0", 0)

    def test_5_part_paid_then_fully_returned(self):
        inv = self.sell(method="cash", paid="500", due_date=self.yesterday)
        self.give_back(inv, method="cash")
        self.check("0", "0", 0)

    def test_6_last_months_sale_returned_this_month(self):
        inv = self.sell(price="500", method="cash", paid="537.50",
                        issue_date=self.today.replace(day=1) - timedelta(days=3))
        self.give_back(inv, method="cash")
        self.check("-500", "0", 0)

    def test_7_goods_returned_delivery_kept(self):
        inv = self.sell(shipping_amount=D("100"))
        self.give_back(inv)
        self.check("100", "107.50", 0)

    def test_8_voided_and_proforma_invoices_count_for_nothing(self):
        inv = self.sell(due_date=self.yesterday)
        self.sell(method="cash", is_proforma=True, due_date=self.yesterday)
        draft = self.sell(method="cash", is_proforma=True, due_date=self.yesterday)
        _set_org(str(self.c.id))
        Invoice.objects.filter(pk=draft.pk).update(status="draft")
        SaleService.void_invoice(inv, self.owner_c, reason_code="customer_cancelled")
        _set_org(SENTINEL)
        self.check("0", "0", 0)

    def test_9_no_sales_access_shows_nothing(self):
        self.sell(due_date=self.yesterday)
        _set_org(str(self.c.id))
        ModulePermission.objects.update_or_create(
            membership=Membership.objects.get(organisation=self.c, user=self.partner),
            module="sales", defaults={"access_level": "none"})
        _set_org(SENTINEL)
        row = self.figures()
        for key in ("revenue_this_month", "outstanding_balance", "overdue_count", "sales_not_in_books"):
            self.assertIsNone(row[key], key)
        self.assertIsNone(self.data["totals"]["total_revenue"])
        self.assertIsNone(self.data["totals"]["total_outstanding"])

    def test_10_different_currencies_are_never_added(self):
        self.sell()
        self.link(self.a)
        Organisation.objects.filter(pk=self.c.pk).update(currency="USD")
        row = self.figures()
        self.assertEqual((row["org_currency"], row["outstanding_balance"]), ("USD", 1075.0))
        totals = self.data["totals"]
        self.assertTrue(totals["mixed_currencies"])
        self.assertIsNone(totals["currency"])
        self.assertIsNone(totals["total_revenue"])
        self.assertIsNone(totals["total_outstanding"])

    def test_sales_not_yet_in_books_are_counted(self):
        inv = self.sell()
        _set_org(str(self.c.id))
        Invoice.objects.filter(pk=inv.pk).update(gl_post_status="failed")
        _set_org(SENTINEL)
        row = self.figures()
        self.assertEqual(row["sales_not_in_books"], 1)
        self.assertEqual(self.data["totals"]["currency"], "NGN")
        self.assertFalse(self.data["totals"]["mixed_currencies"])
