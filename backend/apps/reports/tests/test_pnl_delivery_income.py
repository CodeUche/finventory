"""
Profit & Loss shows Delivery Income (account 4090) as its own "of which" line inside net sales.
The totals do not move: the line is a part of net sales, and it agrees with the ledger.
"""
from decimal import Decimal

from django.utils import timezone

from apps.reports.services import ReportService
from apps.sales import test_delivery_vat as tdv
from apps.sales.models import Invoice

D = Decimal


class PnlDeliveryIncomeTests(tdv.DeliveryVatBase):
    def pnl(self):
        today = timezone.localdate()
        return ReportService.profit_and_loss(self.org, today, today)

    def test_delivery_income_is_shown_and_is_part_of_net_sales(self):
        self.book()                                  # goods 1,000 + delivery 100
        rev = self.pnl()["revenue"]
        self.assertEqual(rev["delivery_income"], D("100"))
        self.assertEqual(rev["gross_sales"], D("1100"))                # net sales still include it
        self.assertEqual(rev["sales_excl_vat"], D("1100"))
        # it agrees with the ledger account 4090
        self.assertEqual(rev["delivery_income"], -self.net("delivery"))

    def test_totals_are_the_same_as_before(self):
        self.book()
        p = self.pnl()
        self.assertEqual(p["gross_profit"], p["revenue"]["gross_sales"] - p["cost_of_goods_sold"])
        self.assertEqual(p["ledger_reconciliation"]["difference"], D("0"))

    def test_no_delivery_means_a_zero_line(self):
        self.book(shipping_amount="0")
        self.assertEqual(self.pnl()["revenue"]["delivery_income"], D("0"))

    def test_a_void_takes_the_delivery_income_back_out(self):
        inv = self.book()
        self.api.post(f"/api/v1/sales/invoices/{inv.id}/void/",
                      {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        rev = self.pnl()["revenue"]
        self.assertEqual(rev["delivery_income"], D("0"))
        self.assertEqual(rev["gross_sales"], D("0"))

    def test_a_return_that_refunds_the_delivery_reduces_the_line(self):
        inv = self.book()
        res = self.do_return(inv, refund_delivery=True)
        self.assertEqual(res.status_code, 201 if res.status_code == 201 else 200, getattr(res, "data", None))
        rev = self.pnl()["revenue"]
        self.assertEqual(rev["delivery_income"], D("0"))
        self.assertEqual(rev["delivery_income"], -self.net("delivery"))
