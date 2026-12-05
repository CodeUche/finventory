"""
The SALES side of withholding tax reads the same editable, dated rate schedule as purchases
(apps.tax.wht.schedule_rate_for). Invoice 2,150 = 2,000 + 150 VAT; the base excludes VAT.

The old ways of naming a rate keep working: a typed percentage (which still wins) and a row of
the older WHTRate list. They are also the fallback when the schedule has nothing for the date.
"""

from datetime import timedelta

from django.utils import timezone

from apps.sales import withholding
from apps.sales.cash_models import SaleWithholding
from apps.sales.test_wpd_cash_handling import CashBase, WHT_URL
from apps.sales.test_new_sale_and_invoice import D, URL
from apps.tax.models import WHTRate, WHTScheduleRate
from apps.tax.wht import seed_default_schedule

PROPOSAL = f"{WHT_URL}proposal/"
TYPES = f"{WHT_URL}payment-types/"


class ScheduleDrivenSalesWhtTests(CashBase):

    def proposal(self, inv, client=None, **params):
        return (client or self.api).get(PROPOSAL, {"invoice": str(inv.id), "amount": "2150", **params})

    def test_goods_company_2_percent_is_40_and_cash_2110(self):
        inv = self.credit_invoice()
        res = self.proposal(inv, payment_type="goods")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(D(res.data["base_amount"]), D("2000"))
        self.assertEqual(D(res.data["rate_percent"]), D("2"))
        self.assertEqual(D(res.data["proposed_amount"]), D("40"))
        self.assertEqual(D(res.data["cash_to_receive"]), D("2110"))
        self.assertEqual(res.data["rate_source"], "schedule")
        self.assertEqual(res.data["payee_type"], "company")

    def test_individual_royalty_is_5_percent_and_company_is_10(self):
        inv = self.credit_invoice()
        res = self.proposal(inv, payment_type="royalty", payee_type="individual")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((D(res.data["rate_percent"]), D(res.data["proposed_amount"])), (D("5"), D("100")))
        res = self.proposal(inv, payment_type="royalty")
        self.assertEqual((D(res.data["rate_percent"]), D(res.data["proposed_amount"])), (D("10"), D("200")))

    def test_the_row_in_force_on_the_payment_date_is_used(self):
        inv = self.credit_invoice()
        seed_default_schedule(self.org)
        start = timezone.localdate() + timedelta(days=30)
        WHTScheduleRate.objects.create(organisation=self.org, payment_type="goods", label="Supply of goods",
                                       company_rate=D("3"), individual_rate=D("3"), effective_from=start)
        res = self.proposal(inv, payment_type="goods")
        self.assertEqual(D(res.data["proposed_amount"]), D("40"))           # today: still 2%
        res = self.proposal(inv, payment_type="goods", payment_date=str(start))
        self.assertEqual(D(res.data["proposed_amount"]), D("60"))           # from that date: 3%
        res = self.proposal(inv, payment_type="goods", payment_date=str(start - timedelta(days=1)))
        self.assertEqual(D(res.data["proposed_amount"]), D("40"))

    def test_a_typed_percentage_still_wins_over_the_schedule(self):
        inv = self.credit_invoice()
        res = self.proposal(inv, payment_type="goods", rate_percent="10")
        self.assertEqual(D(res.data["proposed_amount"]), D("200"))
        self.assertEqual(res.data["rate_source"], "typed")

    def test_the_older_rate_list_works_as_before(self):
        inv = self.credit_invoice()
        old = WHTRate.objects.create(organisation=self.org, transaction_type="Old list row",
                                     company_rate=D("7"), individual_rate=D("1"))
        res = self.proposal(inv, wht_rate_id=str(old.id))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((D(res.data["proposed_amount"]), res.data["rate_source"]), (D("140"), "rate_list"))

    def test_no_schedule_row_falls_back_to_the_rate_list_or_asks_for_a_percentage(self):
        inv = self.credit_invoice()
        seed_default_schedule(self.org)
        WHTScheduleRate.objects.filter(organisation=self.org).update(is_active=False)   # nothing usable
        old = WHTRate.objects.create(organisation=self.org, transaction_type="Fallback row",
                                     company_rate=D("7"), individual_rate=D("7"))
        res = self.proposal(inv, payment_type="goods", wht_rate_id=str(old.id))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((D(res.data["proposed_amount"]), res.data["rate_source"]), (D("140"), "rate_list"))
        res = self.proposal(inv, payment_type="goods")
        self.assertEqual(res.status_code, 422)
        self.assertIn("type the percentage", res.data["error"])
        res = self.proposal(inv, payment_type="goods", rate_percent="2")
        self.assertEqual(D(res.data["proposed_amount"]), D("40"))
        types = self.api.get(TYPES)
        self.assertEqual(types.status_code, 200)
        self.assertEqual(types.data["results"], [])

    def test_bad_payee_type_and_bad_date_are_refused(self):
        inv = self.credit_invoice()
        self.assertEqual(self.proposal(inv, payment_type="goods", payee_type="robot").status_code, 400)
        self.assertEqual(self.proposal(inv, payment_type="goods", payment_date="soon").status_code, 400)

    def test_recording_the_receipt_with_a_payment_type_uses_the_schedule(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_payment_type="goods", wht_amount="40.00")
        self.assertEqual(res.status_code, 201, res.data)
        pay = inv.payments.get()
        self.assertEqual((pay.wht_amount, pay.cash_received), (D("40"), D("2110")))
        row = SaleWithholding.objects.get(organisation=self.org)
        self.assertEqual((row.rate_percent, row.base_amount, row.proposed_amount, row.amount),
                         (D("2"), D("2000"), D("40"), D("40")))
        self.assertFalse(res.data.get("wht_warning"))
        lines = self.entry_lines(self.receipt(str(pay.id)))
        self.assertEqual(lines["wht"], (D("40"), D("0")))
        self.assertEqual(lines["bank"], (D("2110"), D("0")))

    def test_without_an_amount_the_schedule_figure_is_taken_and_a_different_amount_warns(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_payment_type="royalty", wht_payee_type="individual")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(inv.payments.get().wht_amount, D("100"))
        inv2 = self.credit_invoice()
        res = self.pay_with(inv2, "2150.00", wht_payment_type="goods", wht_amount="40.50")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIn("40.50", res.data["wht_warning"])
        self.assertEqual(inv2.payments.get().wht_amount, D("40.5"))         # what the customer did, not blocked

    def test_payment_types_for_the_picker_with_todays_rates(self):
        res = self.api.get(TYPES)
        self.assertEqual(res.status_code, 200, res.data)
        rows = {r["code"]: r for r in res.data["results"]}
        self.assertEqual(D(rows["goods"]["company_rate"]), D("2"))
        self.assertEqual((D(rows["royalty"]["company_rate"]), D(rows["royalty"]["individual_rate"])), (D("10"), D("5")))
        self.assertIn("label", rows["goods"])

    def test_sales_staff_can_use_the_picker_but_not_without_the_sales_module(self):
        self.assertEqual(self.staff_client("staff").get(TYPES).status_code, 200)
        self.assertEqual(self.staff_client("staff", module_access=None).get(TYPES).status_code, 403)

    def test_tenant_isolation(self):
        inv = self.credit_invoice()
        other_client, other_org = self.other_org_client()
        # another business cannot read this invoice's proposal
        self.assertEqual(self.proposal(inv, client=other_client, payment_type="goods").status_code, 404)
        # and its own schedule edits never change ours
        seed_default_schedule(other_org)
        WHTScheduleRate.objects.filter(organisation=other_org, payment_type="goods").update(
            company_rate=D("99"), individual_rate=D("99"))
        self.assertEqual(D(self.proposal(inv, payment_type="goods").data["proposed_amount"]), D("40"))
        mine = {r["code"]: r for r in self.api.get(TYPES).data["results"]}
        self.assertEqual(D(mine["goods"]["company_rate"]), D("2"))
        theirs = {r["code"]: r for r in other_client.get(TYPES).data["results"]}
        self.assertEqual(D(theirs["goods"]["company_rate"]), D("99"))
        # another organisation's old-list row is still refused
        foreign = WHTRate.objects.create(organisation=other_org, transaction_type="Theirs",
                                         company_rate=D("9"), individual_rate=D("9"))
        self.assertEqual(self.proposal(inv, wht_rate_id=str(foreign.id)).status_code, 422)

    def test_resolve_rate_keeps_its_old_calls_working(self):
        self.assertEqual(withholding.resolve_rate(self.org, rate_percent="5"), (D("5"), None))
        with self.assertRaisesMessage(ValueError, "Choose a withholding rate or type the percentage."):
            withholding.resolve_rate(self.org)
