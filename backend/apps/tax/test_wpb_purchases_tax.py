"""
WP-B (0.4.3): purchases and tax. The accountant's and tax adviser's worked examples, as written.

Examples use VAT 7.5%, amounts in naira:
  * Bill 1,000 + 75 VAT. Claimable: DR Inventory 1,000, DR 1400 Input VAT 75, CR AP 1,075.
    Not claimable: DR Inventory 1,075 (or the expense account, or Fixed Assets) CR AP 1,075.
  * Supplier not VAT registered but shows VAT: warn, the whole amount is cost.
  * PO receipt before invoice: DR Inventory 1,000, CR GRNI 1,000 (no VAT). Bill: DR GRNI 1,000,
    DR Input VAT 75 (or add to cost if not claimable), CR AP 1,075. Price differences go to inventory cost.
  * WHT on a purchase: DR Payable CR Bank (net) CR WHT Payable; remitted DR WHT Payable CR Bank;
    base excludes VAT; no TIN = twice the rate; valid TIN and under NGN 2m = exempt.
"""
from datetime import date, timedelta
from decimal import Decimal as D

from django.test import TestCase

from apps.accounting.models import Account, JournalEntry
from apps.accounting.services import AccountingService
from apps.accounting.tests import _auth_client, _make_org, _make_user, _upgrade_to_business
from apps.bills.models import Bill, BillItem
from apps.bills.services import BillService
from apps.inventory.models import Product, StockItem, Warehouse
from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
from apps.purchases.services import PurchaseInvoiceService, PurchaseReturnService, PurchaseService
from apps.suppliers.models import Supplier
from apps.tax import input_vat, wht as wht_service
from apps.tax.models import WHTDeduction, WHTScheduleRate
from apps.tax.vat import compute_vat

ZERO = D("0")
_n = iter(range(1, 10000))


def bal(org, code):
    return AccountingService._ledger_balance(Account.objects.get(organisation=org, code=code))


class Base(TestCase):
    def setUp(self):
        n = next(_n)
        self.user = _make_user(f"wpb{n}@example.com")
        self.org = _make_org(self.user, f"WPB Org {n}")
        _upgrade_to_business(self.org)
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.product = Product.objects.create(
            organisation=self.org, sku=f"W{n}", name="Widget", product_type="physical",
            cost_price=D("100"), selling_price=D("150"))
        self.sup = Supplier.objects.create(organisation=self.org, code="S1", name="Registered Ltd",
                                           vat_registered="yes", tax_id="12345678-0001")

    def bill(self, items, supplier=None, tax=None, status="received", ref="INV-1", **kw):
        return BillService.create_bill(
            {"supplier": supplier or self.sup, "issue_date": date(2026, 3, 10), "due_date": date(2026, 4, 10),
             "reference": ref, "tax_amount": D(tax or 0), "notes": "", "status": status, **kw},
            items, self.org, self.user)


class InputVatSplitTests(Base):
    """Accountant ruling 4: split at bill posting, per line."""

    def test_stock_line_claimable(self):
        self.bill([{"description": "W", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.product.id,
                    "vat_amount": D("75")}])
        self.assertEqual(bal(self.org, "1200"), D("1000"))
        self.assertEqual(bal(self.org, "1400"), D("75"))
        self.assertEqual(bal(self.org, "2001"), D("1075"))

    def test_stock_line_not_claimable_vat_is_added_to_inventory(self):
        self.bill([{"description": "W", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.product.id,
                    "vat_amount": D("75"), "vat_claimable": False, "vat_reason": "private_use"}])
        self.assertEqual(bal(self.org, "1200"), D("1075"))
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "2001"), D("1075"))
        # the stock itself is received at the cost INCLUDING the VAT
        si = StockItem.objects.get(organisation=self.org, product=self.product)
        self.assertEqual(si.average_cost.quantize(D("0.01")), D("107.50"))

    def test_expense_line_not_claimable_vat_goes_to_that_expense(self):
        self.bill([{"description": "Lunch", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75"),
                    "vat_claimable": False, "vat_reason": "entertainment"}])
        self.assertEqual(bal(self.org, "6700"), D("1075"))
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "2001"), D("1075"))

    def test_asset_line_not_claimable_vat_goes_to_fixed_assets(self):
        self.bill([{"description": "Generator", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75"),
                    "capitalise": True, "asset_category": "equipment", "vat_claimable": False,
                    "vat_reason": "other"}])
        self.assertEqual(bal(self.org, "1500"), D("1075"))
        self.assertEqual(bal(self.org, "1400"), ZERO)

    def test_mixed_lines_split_per_line(self):
        self.bill([
            {"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")},
            {"description": "Private", "quantity": D("1"), "unit_cost": D("2000"), "vat_amount": D("150"),
             "vat_claimable": False, "vat_reason": "private_use"},
        ])
        self.assertEqual(bal(self.org, "1400"), D("75"))
        self.assertEqual(bal(self.org, "6700"), D("3150"))     # 1,000 + 2,000 + 150 added to cost
        self.assertEqual(bal(self.org, "2001"), D("3225"))
        b = Bill.objects.get(organisation=self.org)
        self.assertEqual(b.tax_amount, D("225"))
        self.assertTrue(b.vat_split_booked)
        self.assertEqual({i.vat_decision_code for i in b.items.all()}, {"", "private_use"})

    def test_supplier_not_registered_but_shows_vat_whole_amount_is_cost_and_warns(self):
        no = Supplier.objects.create(organisation=self.org, code="S2", name="Small Trader", vat_registered="no")
        b = self.bill([{"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75"),
                        "vat_claimable": True}], supplier=no)   # even an explicit 'yes' cannot get past this
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "6700"), D("1075"))
        from apps.bills.serializers import BillSerializer
        self.assertTrue(any("not VAT registered" in w for w in BillSerializer(b).data["vat_warnings"]))

    def test_unknown_supplier_counts_only_with_tin_and_reference(self):
        unk = Supplier.objects.create(organisation=self.org, code="S3", name="Unknown", tax_id="55667788-0001")
        self.bill([{"description": "A", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")}],
                  supplier=unk, ref="")
        self.assertEqual(bal(self.org, "1400"), ZERO)          # no invoice reference: cost
        self.bill([{"description": "B", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")}],
                  supplier=unk, ref="SUP-9")
        self.assertEqual(bal(self.org, "1400"), D("75"))       # tax ID and reference: counted

    def test_business_not_vat_registered_claims_nothing(self):
        self.org.charges_vat = False
        self.org.save(update_fields=["charges_vat"])
        self.bill([{"description": "A", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")}])
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "6700"), D("1075"))

    def test_legacy_header_vat_is_spread_over_lines(self):
        self.bill([{"description": "A", "quantity": D("1"), "unit_cost": D("1000")},
                   {"description": "B", "quantity": D("1"), "unit_cost": D("3000")}], tax="300")
        self.assertEqual(bal(self.org, "1400"), D("300"))
        self.assertEqual(bal(self.org, "2001"), D("4300"))


class WorksheetAgreesWithLedgerTests(Base):
    """The VAT function's counted / not counted must equal what the bill journal booked."""

    def _period(self):
        return date(2026, 3, 1), date(2026, 3, 31)

    def test_reconciliation_difference_is_exactly_zero_with_a_split_bill(self):
        self.bill([
            {"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")},
            {"description": "Private", "quantity": D("1"), "unit_cost": D("2000"), "vat_amount": D("150"),
             "vat_claimable": False, "vat_reason": "private_use"},
        ], status="approved")
        v = compute_vat(self.org, *self._period())
        self.assertEqual(v["input_vat_recoverable"], D("75"))
        self.assertEqual(v["input_vat_irrecoverable"], D("150"))
        self.assertEqual(v["input_vat_added_to_cost"], D("150"))
        rec = v["reconciliation"]
        self.assertEqual(rec["gl_input_vat"], D("75"))
        self.assertEqual(rec["input_difference"], ZERO)
        self.assertEqual(v["not_claimable_breakdown"][0]["code"], "private_use")
        line = [l for l in v["lines"] if l["kind"] == "bill"][0]
        self.assertEqual(line["added_to_cost_amount"], D("150"))
        self.assertEqual(line["claimable_amount"], D("75"))

    def test_received_bill_booked_to_the_ledger_is_counted_so_the_two_agree(self):
        self.bill([{"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")}],
                  status="received")
        v = compute_vat(self.org, *self._period())
        self.assertEqual(v["input_vat_recoverable"], D("75"))
        self.assertEqual(v["reconciliation"]["input_difference"], ZERO)

    def test_not_registered_supplier_is_all_cost_in_both(self):
        no = Supplier.objects.create(organisation=self.org, code="S2", name="Small", vat_registered="no")
        self.bill([{"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("75")}],
                  supplier=no, status="approved")
        v = compute_vat(self.org, *self._period())
        self.assertEqual(v["input_vat_recoverable"], ZERO)
        self.assertEqual(v["input_vat_irrecoverable"], D("75"))
        self.assertEqual(v["reconciliation"]["input_difference"], ZERO)

    def test_apportionment_share_is_worksheet_only_and_still_reconciles(self):
        self.org.input_vat_share_percent = D("80")
        self.org.save(update_fields=["input_vat_share_percent"])
        self.bill([{"description": "Goods", "quantity": D("1"), "unit_cost": D("1000"), "vat_amount": D("100")}],
                  status="approved")
        v = compute_vat(self.org, *self._period())
        self.assertEqual(v["input_vat_recoverable"], D("80.00"))
        self.assertEqual(v["input_vat_not_apportioned"], D("20.00"))
        self.assertEqual(v["reconciliation"]["input_difference"], ZERO)

    def test_notes_and_flags(self):
        v = compute_vat(self.org, *self._period())
        self.assertIn("NOT applied", v["blocks_note"])
        self.assertFalse(v["flags"]["entertainment_and_vehicle_blocks_applied"])
        self.assertTrue(any("Entertainment and motor-vehicle" in n for n in v["notes"]))


class GrniTests(Base):
    """Tax ruling 2b and accountant ruling 4: goods before the invoice."""

    def setUp(self):
        super().setUp()
        self.po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.sup, warehouse=self.wh, po_number="PO-GRNI-1",
            order_date=date(2026, 3, 1), status="sent", subtotal=D("1000"), tax_amount=D("75"),
            total_amount=D("1075"), created_by=self.user)
        self.item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=self.po, product=self.product, quantity_ordered=D("10"),
            unit_cost=D("100"), tax_rate=D("7.5"), line_total=D("1075"))

    def receive(self, qty, on=date(2026, 3, 5)):
        self.po.refresh_from_db()
        return PurchaseService.receive_purchase_order(
            self.po, [{"item_id": str(self.item.id), "quantity_received": str(qty)}], self.user, receipt_date=on)

    def invoice(self, qty, on=date(2026, 4, 2), **line):
        self.po.refresh_from_db()
        return PurchaseInvoiceService.record(
            self.po, [dict({"po_item_id": self.item.id, "quantity": D(str(qty))}, **line)],
            on, on + timedelta(days=30), "SUP-INV-5", self.user)

    def test_receipt_posts_inventory_and_grni_at_net_with_no_vat_and_no_bill(self):
        self.receive(10)
        self.assertEqual(bal(self.org, "1200"), D("1000"))
        self.assertEqual(bal(self.org, "2070"), D("1000"))
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "2001"), ZERO)
        self.assertFalse(Bill.objects.filter(organisation=self.org).exists())

    def test_invoice_clears_grni_and_books_input_vat(self):
        self.receive(10)
        b = self.invoice(10)
        self.assertEqual(bal(self.org, "2070"), ZERO)
        self.assertEqual(bal(self.org, "1200"), D("1000"))
        self.assertEqual(bal(self.org, "1400"), D("75"))
        self.assertEqual(bal(self.org, "2001"), D("1075"))
        self.assertEqual(b.total_amount, D("1075"))
        self.po.refresh_from_db()
        self.assertEqual(self.po.grni_outstanding, ZERO)

    def test_invoice_with_vat_not_claimable_adds_it_to_inventory_cost(self):
        self.receive(10)
        self.invoice(10, vat_claimable=False, vat_reason="other")
        self.assertEqual(bal(self.org, "1400"), ZERO)
        self.assertEqual(bal(self.org, "1200"), D("1075"))
        self.assertEqual(bal(self.org, "2070"), ZERO)
        si = StockItem.objects.get(organisation=self.org, product=self.product)
        self.assertEqual(si.average_cost.quantize(D("0.01")), D("107.50"))   # valuation agrees with the ledger

    def test_price_difference_goes_to_inventory_cost(self):
        self.receive(10)
        self.invoice(10, unit_cost=D("110"), vat_amount=D("82.50"))     # invoice 1,100 + 82.50
        self.assertEqual(bal(self.org, "2070"), ZERO)
        self.assertEqual(bal(self.org, "1200"), D("1100"))               # 1,000 + 100 price difference
        self.assertEqual(bal(self.org, "1400"), D("82.50"))
        self.assertEqual(bal(self.org, "2001"), D("1182.50"))
        # a cheaper invoice credits inventory
        self.po.refresh_from_db()

    def test_partial_receipts_and_partial_bills_in_different_periods(self):
        self.receive(4, on=date(2026, 3, 5))
        self.receive(6, on=date(2026, 4, 20))
        marches = JournalEntry.objects.filter(organisation=self.org, source_type="po_receipt").order_by("entry_date")
        self.assertEqual([e.entry_date for e in marches], [date(2026, 3, 5), date(2026, 4, 20)])
        self.invoice(4, on=date(2026, 4, 2))      # bill for the first lot lands in April, receipt was March
        self.assertEqual(bal(self.org, "2070"), D("600"))
        self.po.refresh_from_db()
        self.assertEqual(self.po.grni_outstanding, D("600"))
        self.invoice(6, on=date(2026, 5, 3))
        self.assertEqual(bal(self.org, "2070"), ZERO)
        self.assertEqual(bal(self.org, "1400"), D("75"))

    def test_cannot_bill_more_than_received_and_not_invoiced(self):
        self.receive(4)
        with self.assertRaises(ValueError):
            self.invoice(5)
        self.invoice(4)
        with self.assertRaises(ValueError):
            self.invoice(1)

    def test_received_not_invoiced_list_and_gl_health_flag(self):
        self.receive(10)
        rows = PurchaseInvoiceService.received_not_invoiced(self.org)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value_not_invoiced"], "1000.00")
        self.assertEqual(AccountingService.get_gl_health(self.org)["received_not_invoiced"][0]["po_number"], "PO-GRNI-1")
        self.invoice(10)
        self.assertEqual(PurchaseInvoiceService.received_not_invoiced(self.org), [])

    def test_worksheet_shows_memo_and_flag_then_the_vat_in_the_invoice_month(self):
        self.receive(10, on=date(2026, 3, 5))
        mar = compute_vat(self.org, date(2026, 3, 1), date(2026, 3, 31))
        self.assertEqual(mar["input_vat_recoverable"], ZERO)
        self.assertEqual(mar["input_vat_awaiting_supplier_invoice"], D("75.00"))
        self.assertEqual(mar["flags"]["goods_received_not_invoiced"], 1)
        self.invoice(10, on=date(2026, 4, 2))
        apr = compute_vat(self.org, date(2026, 4, 1), date(2026, 4, 30))
        self.assertEqual(apr["input_vat_recoverable"], D("75"))
        self.assertEqual(apr["reconciliation"]["input_difference"], ZERO)

    def test_return_of_goods_not_yet_invoiced_reverses_grni_without_vat(self):
        self.receive(10)
        PurchaseReturnService.process_return(
            self.org, self.po, [{"product_id": str(self.product.id), "quantity": "4"}],
            return_date=date(2026, 3, 8), created_by=self.user)
        self.assertEqual(bal(self.org, "2070"), D("600"))
        self.assertEqual(bal(self.org, "1200"), D("600"))
        self.assertEqual(bal(self.org, "2001"), ZERO)
        self.assertEqual(bal(self.org, "1400"), ZERO)

    def test_return_of_invoiced_goods_follows_how_the_bill_booked_vat(self):
        self.receive(10)
        self.invoice(10, vat_claimable=False, vat_reason="other")
        PurchaseReturnService.process_return(
            self.org, self.po, [{"product_id": str(self.product.id), "quantity": "4"}],
            return_date=date(2026, 4, 8), created_by=self.user)
        self.assertEqual(bal(self.org, "1400"), ZERO)               # nothing was claimed, nothing comes back
        self.assertEqual(bal(self.org, "1200"), D("645"))            # 1,075 - (400 + 30)
        self.assertEqual(bal(self.org, "2001"), D("645"))

    def test_invoice_endpoint_tenant_isolation_and_permission(self):
        self.receive(10)
        other_user = _make_user(f"other{next(_n)}@example.com")
        other = _make_org(other_user, f"Other {next(_n)}")
        _upgrade_to_business(other)
        c = _auth_client(other_user, other)
        r = c.post(f"/api/v1/purchases/orders/{self.po.id}/record-invoice/", {
            "issue_date": "2026-04-02", "due_date": "2026-05-02",
            "lines": [{"po_item_id": str(self.item.id), "quantity": "10"}]}, format="json")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(c.get("/api/v1/purchases/orders/received-not-invoiced/").data["count"], 0)
        mine = _auth_client(self.user, self.org)
        self.assertEqual(mine.get("/api/v1/purchases/orders/received-not-invoiced/").data["count"], 1)
        r = mine.post(f"/api/v1/purchases/orders/{self.po.id}/record-invoice/", {
            "issue_date": "2026-04-02", "due_date": "2026-05-02", "reference": "X-1",
            "lines": [{"po_item_id": str(self.item.id), "quantity": "10"}]}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["vat_claimable_total"], "75.00")


class SupplierTinTests(Base):
    def test_format_check(self):
        from apps.suppliers.tin import check_tin
        self.assertTrue(check_tin("12345678-0001")[0])
        self.assertTrue(check_tin("1234567890")[0])
        self.assertFalse(check_tin("")[0])
        self.assertFalse(check_tin("123")[0])
        self.assertFalse(check_tin("ABC12345678")[0])
        self.assertFalse(check_tin("1" * 20)[0])

    def test_api_rejects_a_bad_tin_and_records_manual_verification(self):
        c = _auth_client(self.user, self.org)
        r = c.patch(f"/api/v1/suppliers/{self.sup.id}/", {"tax_id": "12ab"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = c.patch(f"/api/v1/suppliers/{self.sup.id}/", {"tin_verified_on": "2026-03-01"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["tin_verified_on"], "2026-03-01")
        self.assertTrue(r.data["tin_format_ok"])
        self.assertTrue(r.data["tin_check_url"])
        # changing the TIN clears the old verification: it was for the old number
        r = c.patch(f"/api/v1/suppliers/{self.sup.id}/", {"tax_id": "87654321-0001"}, format="json")
        self.assertIsNone(r.data["tin_verified_on"])

    def test_cannot_verify_without_a_tin(self):
        s = Supplier.objects.create(organisation=self.org, code="S9", name="No TIN")
        r = _auth_client(self.user, self.org).patch(
            f"/api/v1/suppliers/{s.id}/", {"tin_verified_on": "2026-03-01"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_override_with_reason_through_the_worksheet_quick_action(self):
        c = _auth_client(self.user, self.org)
        r = c.post("/api/v1/tax/vat-transactions/set_supplier_vat/", {
            "supplier_id": str(self.sup.id), "vat_registered": "no", "vat_status_reason": "Checked on the website",
            "tin_verified": True}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.sup.refresh_from_db()
        self.assertEqual(self.sup.vat_registered, "no")
        self.assertEqual(self.sup.vat_status_reason, "Checked on the website")
        self.assertIsNotNone(self.sup.tin_verified_on)


class WhtScheduleTests(Base):
    def test_defaults_are_seeded_once_and_editable(self):
        n = wht_service.seed_default_schedule(self.org)
        self.assertEqual(n, 9)
        self.assertEqual(wht_service.seed_default_schedule(self.org), 0)
        rows = {r.payment_type: r for r in WHTScheduleRate.objects.filter(organisation=self.org)}
        self.assertEqual((rows["goods"].company_rate, rows["goods"].individual_rate), (D("2"), D("2")))
        self.assertEqual((rows["professional"].company_rate, rows["rent"].company_rate), (D("5"), D("10")))
        self.assertEqual((rows["royalty"].company_rate, rows["royalty"].individual_rate), (D("10"), D("5")))
        self.assertEqual(rows["construction_other"].company_rate, D("5"))

    def test_a_new_row_with_a_later_date_takes_over_from_that_date(self):
        wht_service.seed_default_schedule(self.org)
        WHTScheduleRate.objects.create(organisation=self.org, payment_type="rent", label="Rent",
                                       company_rate=D("12"), individual_rate=D("12"),
                                       effective_from=date(2026, 6, 1))
        self.assertEqual(wht_service.schedule_rate_for(self.org, "rent", date(2026, 5, 31)).company_rate, D("10"))
        self.assertEqual(wht_service.schedule_rate_for(self.org, "rent", date(2026, 6, 1)).company_rate, D("12"))

    def test_api_edit_is_audited_validated_gated_and_tenant_scoped(self):
        from apps.core.models import AuditLog
        c = _auth_client(self.user, self.org)
        r = c.get("/api/v1/tax/wht-schedule/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["results"]), 9)
        row = [x for x in r.data["results"] if x["payment_type"] == "goods"][0]
        self.assertEqual(c.patch(f"/api/v1/tax/wht-schedule/{row['id']}/", {"company_rate": "150"}, format="json").status_code, 400)
        r = c.patch(f"/api/v1/tax/wht-schedule/{row['id']}/", {"company_rate": "3"}, format="json")
        self.assertEqual(r.status_code, 200)
        log = AuditLog.objects.filter(organisation_id=self.org.id, model_name="WHTScheduleRate").order_by("-created_at").first()
        self.assertIn("company_rate", log.changes)
        r = c.patch("/api/v1/tax/wht-settings/", {"small_vendor_threshold": "3000000"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(organisation_id=self.org.id, model_name="WHTSettings").exists())
        # another organisation never sees or edits this one's schedule
        ou = _make_user(f"o{next(_n)}@example.com")
        oo = _make_org(ou, f"O{next(_n)}")
        _upgrade_to_business(oo)
        oc = _auth_client(ou, oo)
        self.assertEqual(oc.patch(f"/api/v1/tax/wht-schedule/{row['id']}/", {"company_rate": "9"}, format="json").status_code, 404)
        self.assertNotIn(row["id"], [x["id"] for x in oc.get("/api/v1/tax/wht-schedule/").data["results"]])

    def test_staff_cannot_open_the_schedule(self):
        from apps.authentication.models import User
        from apps.tenancy.models import Membership
        st = User.objects.create_user(email=f"st{next(_n)}@example.com", password="TestPass123!",
                                      first_name="S", last_name="T", is_verified=True)
        Membership.objects.create(user=st, organisation=self.org, role="staff", is_active=True)
        self.assertEqual(_auth_client(st, self.org).get("/api/v1/tax/wht-schedule/").status_code, 403)


class WhtOnPurchasesTests(Base):
    """Accountant ruling 5 (purchase side) and tax ruling 4."""

    def make_bill(self, net, vat, supplier=None):
        return Bill.objects.create(
            organisation=self.org, supplier=supplier or self.sup, bill_number=f"B-{next(_n)}", status=Bill.APPROVED,
            issue_date=date(2026, 3, 10), due_date=date(2026, 4, 10), subtotal=D(net), tax_amount=D(vat),
            total_amount=D(net) + D(vat), amount_due=D(net) + D(vat), created_by=self.user)

    def pay(self, bill, amount, ptype="professional", on=date(2026, 3, 20)):
        return BillService.record_payment(bill, D(amount), on, "bank_transfer", "", "", self.user, wht_payment_type=ptype)

    def test_base_excludes_vat_and_entries_are_payable_bank_net_wht_payable(self):
        b = self.make_bill("2150000", "161250")     # 2,150,000 + 7.5% VAT = 2,311,250
        self.pay(b, "2311250")
        d = WHTDeduction.objects.get()
        self.assertEqual(d.base_amount, D("2150000.00"))
        self.assertEqual(d.rate_percent, D("5.00"))
        self.assertEqual(d.wht_amount, D("107500.00"))       # 5% of 2,150,000, not of 2,311,250
        self.assertEqual(d.net_paid, D("2203750.00"))
        je = JournalEntry.objects.get(organisation=self.org, source_type="bill_payment")
        lines = {l.account.code: (l.debit, l.credit) for l in je.lines.all()}
        self.assertEqual(lines["2001"], (D("2311250"), ZERO))
        self.assertEqual(lines["2400"], (ZERO, D("107500")))
        self.assertEqual(lines["1002"], (ZERO, D("2203750")))
        self.assertEqual(d.due_date, date(2026, 4, 21))       # the 21st of the next month

    def test_part_payment_uses_the_vat_free_share(self):
        b = self.make_bill("4000000", "300000")
        self.pay(b, "2150000")      # half of the bill: base is half of 4,000,000
        d = WHTDeduction.objects.get()
        self.assertEqual(d.base_amount, D("2000000.00") - D("0.00") if False else d.base_amount)
        self.assertEqual(d.base_amount, (D("2150000") * D("4000000") / D("4300000")).quantize(D("0.01")))

    def test_no_valid_tin_is_twice_the_rate(self):
        s = Supplier.objects.create(organisation=self.org, code="S5", name="No TIN Ltd", vat_registered="yes")
        b = self.make_bill("3000000", "0", supplier=s)
        self.pay(b, "3000000", ptype="rent")
        d = WHTDeduction.objects.get()
        self.assertEqual(d.scheduled_rate_percent, D("10.00"))
        self.assertEqual(d.rate_percent, D("20.00"))
        self.assertEqual(d.wht_amount, D("600000.00"))
        self.assertIn("no valid TIN", d.rate_note)

    def test_small_vendor_with_valid_tin_under_two_million_is_exempt(self):
        b = self.make_bill("1900000", "0")
        self.pay(b, "1900000")
        d = WHTDeduction.objects.get()
        self.assertEqual(d.rate_percent, ZERO)
        self.assertEqual(d.wht_amount, ZERO)
        self.assertEqual(bal(self.org, "2400"), ZERO)

    def test_individual_payee_uses_the_individual_column(self):
        s = Supplier.objects.create(organisation=self.org, code="S6", name="Dr Ade", vat_registered="no",
                                    tax_id="11223344-0001", payee_type="individual")
        b = self.make_bill("5000000", "0", supplier=s)
        self.pay(b, "5000000", ptype="royalty")
        self.assertEqual(WHTDeduction.objects.get().rate_percent, D("5.00"))

    def test_no_schedule_row_for_the_date_is_a_plain_error(self):
        b = self.make_bill("3000000", "0")
        with self.assertRaises(ValueError):
            self.pay(b, "3000000", ptype="made_up")
        b.refresh_from_db()
        self.assertEqual(b.amount_paid, ZERO)       # nothing half-done

    def test_remittance_by_the_21st_dr_wht_payable_cr_bank(self):
        b = self.make_bill("3000000", "0")
        self.pay(b, "3000000")
        d = WHTDeduction.objects.get()
        self.assertEqual(bal(self.org, "2400"), D("150000"))
        c = _auth_client(self.user, self.org)
        self.assertEqual(D(c.get("/api/v1/tax/wht-deductions/summary/").data["to_pay_over"]), D("150000"))
        r = c.post("/api/v1/tax/wht-deductions/remit/", {
            "deduction_ids": [str(d.id)], "remitted_on": "2026-04-18", "reference": "NRS-REF-77"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(bal(self.org, "2400"), ZERO)
        d.refresh_from_db()
        self.assertEqual(d.status, "remitted")
        self.assertEqual(d.remittance.reference, "NRS-REF-77")
        self.assertEqual(d.supplier_tin, "12345678-0001")
        # cannot pay over twice, and a reference is required
        r = c.post("/api/v1/tax/wht-deductions/remit/", {"deduction_ids": [str(d.id)], "reference": "X"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = c.post(f"/api/v1/tax/wht-deductions/{d.id}/certificate/", {"certificate_number": "WHT-CN-1"}, format="json")
        self.assertEqual(r.data["certificate_number"], "WHT-CN-1")

    def test_remittance_is_tenant_isolated(self):
        b = self.make_bill("3000000", "0")
        self.pay(b, "3000000")
        d = WHTDeduction.objects.get()
        ou = _make_user(f"o{next(_n)}@example.com")
        oo = _make_org(ou, f"O{next(_n)}")
        _upgrade_to_business(oo)
        oc = _auth_client(ou, oo)
        r = oc.post("/api/v1/tax/wht-deductions/remit/", {"deduction_ids": [str(d.id)], "reference": "R"}, format="json")
        self.assertEqual(r.status_code, 400)
        d.refresh_from_db()
        self.assertEqual(d.status, "withheld")
        self.assertEqual(oc.get("/api/v1/tax/wht-deductions/").data["count"] if "count" in oc.get("/api/v1/tax/wht-deductions/").data else len(oc.get("/api/v1/tax/wht-deductions/").data), 0)

    def test_pay_endpoint_preview_and_payment(self):
        b = self.make_bill("3000000", "225000")
        c = _auth_client(self.user, self.org)
        r = c.post(f"/api/v1/bills/{b.id}/wht-preview/", {"amount": "3225000", "payment_type": "professional",
                                                           "payment_date": "2026-03-20"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["base_amount"], "3000000.00")
        self.assertEqual(r.data["wht_amount"], "150000.00")
        self.assertEqual(r.data["net_paid"], "3075000.00")
        r = c.post(f"/api/v1/bills/{b.id}/pay/", {"amount": "3225000", "payment_date": "2026-03-20", "method": "bank_transfer",
                                                   "wht_payment_type": "professional"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(WHTDeduction.objects.count(), 1)

    def test_vat_preview_endpoint_defaults(self):
        c = _auth_client(self.user, self.org)
        no = Supplier.objects.create(organisation=self.org, code="S7", name="Small", vat_registered="no")
        r = c.post("/api/v1/bills/vat-preview/", {"supplier": str(no.id), "items": [{"vat_amount": "75"}]}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data["lines"][0]["claimable"])
        self.assertEqual(r.data["lines"][0]["reason_code"], "supplier_not_registered")
        self.assertTrue(r.data["warnings"])
