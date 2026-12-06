"""
Security finding F4: tax WE withhold on supplier bills.

* The small-supplier exemption looks at the whole bill (before VAT), not each part payment, so
  splitting a large bill into small payments cannot dodge the tax.
* The no-TIN multiplier is 1 to 3, and the rate applied can never go above 100 percent.
"""
from datetime import date
from decimal import Decimal as D

from apps.accounting.tests import _auth_client
from apps.bills.models import Bill
from apps.bills.services import BillService
from apps.suppliers.models import Supplier
from apps.tax import wht as wht_service
from apps.tax.models import WHTDeduction, WHTScheduleRate, WHTSettings
from apps.tax.test_wpb_purchases_tax import Base, _n

ZERO = D("0")


class WhtSecurity(Base):
    def make_bill(self, net, vat, supplier=None):
        return Bill.objects.create(
            organisation=self.org, supplier=supplier or self.sup, bill_number=f"B-{next(_n)}", status=Bill.APPROVED,
            issue_date=date(2026, 3, 10), due_date=date(2026, 4, 10), subtotal=D(net), tax_amount=D(vat),
            total_amount=D(net) + D(vat), amount_due=D(net) + D(vat), created_by=self.user)

    def pay(self, bill, amount, ptype="professional", on=date(2026, 3, 20)):
        return BillService.record_payment(bill, D(amount), on, "bank_transfer", "", "", self.user, wht_payment_type=ptype)

    def test_splitting_a_big_bill_into_small_payments_does_not_make_each_part_exempt(self):
        b = self.make_bill("3000000", "0")
        for _ in range(3):
            self.pay(b, "1000000")
        rows = list(WHTDeduction.objects.filter(bill=b))
        self.assertEqual(len(rows), 3)
        for d in rows:
            self.assertEqual(d.rate_percent, D("5.00"))
            self.assertEqual(d.wht_amount, D("50000.00"))

    def test_a_small_bill_paid_in_parts_stays_exempt(self):
        b = self.make_bill("1900000", "0")
        self.pay(b, "900000")
        self.pay(b, "1000000")
        self.assertEqual([d.wht_amount for d in WHTDeduction.objects.filter(bill=b)], [ZERO, ZERO])

    def test_the_no_tin_multiplier_is_limited_to_1_to_3_in_settings(self):
        c = _auth_client(self.user, self.org)
        for bad in ("0.5", "4", "10", "-1"):
            r = c.patch("/api/v1/tax/wht-settings/", {"no_tin_multiplier": bad}, format="json")
            self.assertEqual(r.status_code, 400, bad)
        for ok in ("1", "2", "3"):
            r = c.patch("/api/v1/tax/wht-settings/", {"no_tin_multiplier": ok}, format="json")
            self.assertEqual(r.status_code, 200, ok)

    def test_an_old_out_of_range_multiplier_is_clamped_when_used(self):
        s = Supplier.objects.create(organisation=self.org, code="S9", name="No TIN 2")
        row = wht_service.get_settings(self.org)
        WHTSettings.objects.filter(pk=row.pk).update(no_tin_multiplier=D("10"))
        c = wht_service.compute_wht(self.org, s, "rent", D("1000000"), date(2026, 3, 20))
        self.assertEqual(c["rate_percent"], D("30"))             # 10% x 3, not x 10

    def test_the_rate_never_goes_above_100_percent(self):
        s = Supplier.objects.create(organisation=self.org, code="S10", name="No TIN 3")
        wht_service.seed_default_schedule(self.org)
        WHTScheduleRate.objects.filter(organisation=self.org, payment_type="rent").update(company_rate=D("60"))
        WHTSettings.objects.filter(organisation=self.org).update(no_tin_multiplier=D("3"))
        wht_service.get_settings(self.org)
        WHTSettings.objects.filter(organisation=self.org).update(no_tin_multiplier=D("3"))
        c = wht_service.compute_wht(self.org, s, "rent", D("1000000"), date(2026, 3, 20))
        self.assertEqual(c["rate_percent"], D("100"))
        self.assertEqual(c["wht_amount"], D("1000000.00"))
