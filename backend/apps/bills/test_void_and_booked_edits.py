"""
Bills: voiding undoes the booking, a booked bill's money can't be re-keyed, and
"approved" goes through the approval rule however it is set.

Voiding a bill only changed its label: the payable, the input VAT and the stock
it received stayed in the books while the payables list and the VAT return left
it out. Editing a received bill replaced its lines without touching its journal,
so the ledger kept the old amounts. Entering a bill as "approved" skipped the
rule the Approve button enforces.
"""

from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.accounting.models import JournalEntry
from apps.accounting.test_ledger_trust import _setup, bal
from apps.accounting.tests import _auth_client
from apps.bills.models import Bill, BillItem
from apps.bills.services import BillService

D = Decimal
ZERO = D("0")


class BillVoidAndBookedEditTests(TestCase):
    def setUp(self):
        from apps.inventory.models import Product, Warehouse
        from apps.suppliers.models import Supplier
        self.user, self.org = _setup("billvoid_owner@example.com", "Bill Void Org")
        self.client = _auth_client(self.user, self.org)
        self.supplier = Supplier.objects.create(organisation=self.org, name="Wholesaler", vat_registered="yes")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        self.widget = Product.objects.create(
            organisation=self.org, sku="BV-1", name="Widget", product_type="physical",
            selling_price=D("150"), cost_price=D("100"))
        self.today = timezone.now().date()

    def _bill(self, status="received", tax="75"):
        return BillService.create_bill(
            {"supplier": self.supplier, "folder": None, "issue_date": self.today,
             "due_date": self.today, "reference": "", "tax_amount": D(tax),
             "notes": "", "status": status},
            [{"description": "Widgets", "quantity": D("10"), "unit_cost": D("100"),
              "product_id": self.widget.id}],
            self.org, self.user)

    def _stock(self):
        from apps.inventory.models import StockItem
        si = StockItem.objects.filter(organisation=self.org, product=self.widget).first()
        return si.quantity_on_hand if si else ZERO

    def _edit_payload(self, bill, **over):
        payload = {
            "supplier": str(self.supplier.id), "issue_date": str(self.today), "due_date": str(self.today),
            "reference": "", "tax_amount": "75", "notes": "", "status": bill.status,
            "items": [{"description": "Widgets", "quantity": 10, "unit_cost": 100}],
        }
        payload.update(over)
        return payload

    # --- void ---------------------------------------------------------------

    def test_voiding_a_booked_bill_takes_it_out_of_the_books(self):
        bill = self._bill()
        self.assertEqual(bal(self.org, "2001"), D("1075"))
        self.assertEqual(self._stock(), D("10"))

        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.VOIDED)
        self.assertEqual(bill.amount_due, ZERO)
        self.assertEqual(bal(self.org, "2001"), ZERO)       # nothing owed to the supplier
        self.assertEqual(bal(self.org, "1400"), ZERO)       # no input VAT claimed
        self.assertEqual(bal(self.org, "1200"), ZERO)       # no stock value
        self.assertEqual(self._stock(), ZERO)               # the stock went back out
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="reversal").count(), 1)

        # A second void, and a ledger retry, book nothing again.
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 400)
        from apps.accounting.services import AccountingService
        ok, _ = AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertFalse(ok)
        self.assertEqual(bal(self.org, "2001"), ZERO)

    def test_a_bill_with_a_payment_cannot_be_voided(self):
        bill = self._bill(status="received")
        BillService.approve_bill(bill, self.user)
        BillService.record_payment(bill, D("100"), self.today, "cash", "", "", self.user)
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("Payments are recorded", res.json()["error"])
        bill.refresh_from_db()
        self.assertNotEqual(bill.status, Bill.VOIDED)
        self.assertEqual(self._stock(), D("10"))

    def test_sold_stock_stops_the_void_and_nothing_changes(self):
        from apps.inventory.services import InventoryService
        bill = self._bill()
        InventoryService.record_movement(
            organisation=self.org, product=self.widget, warehouse=self.wh, quantity=D("-4"),
            movement_type="sale_out", unit_cost=D("100"), reference="SOLD", created_by=self.user)
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("already been sold or moved", res.json()["error"])
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.RECEIVED)
        self.assertEqual(bal(self.org, "2001"), D("1075"))  # the reversal rolled back with it

    def test_a_bill_from_a_locked_month_is_reversed_today_and_the_month_is_untouched(self):
        """Accountant's ruling, condition 1: never post into a locked month."""
        from datetime import timedelta
        from apps.accounting.models import FinancialPeriod
        last_month = self.today.replace(day=1) - timedelta(days=1)
        bill = BillService.create_bill(
            {"supplier": self.supplier, "folder": None, "issue_date": last_month, "due_date": last_month,
             "reference": "", "tax_amount": D("75"), "notes": "", "status": "received"},
            [{"description": "Widgets", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.widget.id}],
            self.org, self.user)
        original = JournalEntry.objects.get(organisation=self.org, source_type="bill_approved", source_ref=str(bill.id))
        FinancialPeriod.objects.create(organisation=self.org, year=last_month.year, month=last_month.month,
                                       is_locked=True)

        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        reversal = JournalEntry.objects.get(organisation=self.org, source_type="reversal", source_ref=str(original.id))
        self.assertEqual(reversal.entry_date, timezone.localdate())
        self.assertIn(f"{timezone.localdate():%d %b %Y}", res.json()["message"])
        original.refresh_from_db()
        self.assertEqual(original.entry_date, last_month)            # the locked month keeps its entry
        self.assertEqual(sum(l.credit for l in original.lines.all()), D("1075"))
        self.assertEqual(bal(self.org, "2001"), ZERO)

    def test_a_bill_whose_posting_failed_gets_no_reversal(self):
        """Accountant's ruling, condition 2: reverse only what was actually posted."""
        from apps.inventory.models import Warehouse
        Warehouse.objects.filter(organisation=self.org).delete()      # the stock line cannot be received
        bill = self._bill()
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "failed")
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertIn("nothing to reverse", res.json()["message"])
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="reversal").count(), 0)
        for code in ("2001", "1400", "1200"):
            self.assertEqual(bal(self.org, code), ZERO, code)        # nothing pushed negative
        self.assertEqual(self._stock(), ZERO)
        from apps.accounting.services import AccountingService
        ok, _ = AccountingService.retry_gl_post(self.org, "bill", str(bill.id), self.user)
        self.assertFalse(ok)                                          # and the retry won't book it now
        self.assertEqual(bal(self.org, "2001"), ZERO)

    def test_a_bill_from_a_purchase_order_points_to_purchase_returns(self):
        from apps.purchases.models import PurchaseOrder
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.supplier, warehouse=self.wh, po_number="PO-BV-1",
            order_date=self.today, status=PurchaseOrder.Status.SENT, created_by=self.user)
        bill = Bill.objects.create(
            organisation=self.org, supplier=self.supplier, bill_number="B-PO-BV", status=Bill.APPROVED,
            issue_date=self.today, due_date=self.today, subtotal=D("1000"), total_amount=D("1000"),
            amount_due=D("1000"), source_purchase_order=po, created_by=self.user)
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("PO-BV-1", res.json()["error"])
        self.assertIn("Purchase Returns", res.json()["error"])

    def test_a_draft_bill_voids_with_nothing_to_reverse(self):
        bill = self._bill(status="draft")
        res = self.client.post(f"/api/v1/bills/{bill.id}/void/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertEqual(JournalEntry.objects.filter(organisation=self.org, source_type="reversal").count(), 0)

    # --- delete -------------------------------------------------------------

    def test_only_a_draft_can_be_deleted(self):
        booked = self._bill()
        res = self.client.delete(f"/api/v1/bills/{booked.id}/")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertTrue(Bill.objects.filter(pk=booked.pk).exists())
        draft = self._bill(status="draft")
        res = self.client.delete(f"/api/v1/bills/{draft.id}/")
        self.assertEqual(res.status_code, 204, res.content[:300])

    # --- editing a booked bill ---------------------------------------------

    def test_a_booked_bills_amounts_cannot_be_rekeyed(self):
        bill = self._bill()
        res = self.client.put(f"/api/v1/bills/{bill.id}/", self._edit_payload(
            bill, items=[{"description": "Widgets", "quantity": 10, "unit_cost": 120}], tax_amount="90"),
            format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("already in your books", res.json()["error"])
        bill.refresh_from_db()
        self.assertEqual(bill.total_amount, D("1075"))
        self.assertEqual(bal(self.org, "2001"), D("1075"))

    def test_a_booked_bills_details_can_still_change_and_its_lines_are_kept(self):
        bill = self._bill()
        line_ids = list(BillItem.objects.filter(bill=bill).values_list("id", flat=True))
        res = self.client.put(f"/api/v1/bills/{bill.id}/", self._edit_payload(
            bill, notes="Delivered to the back door", reference="SUP-778"), format="json")
        self.assertEqual(res.status_code, 200, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.notes, "Delivered to the back door")
        self.assertEqual(bill.reference, "SUP-778")
        # The form does not send the product back; the stored lines (and their stock link) stay.
        self.assertEqual(list(BillItem.objects.filter(bill=bill).values_list("id", flat=True)), line_ids)
        self.assertEqual(BillItem.objects.get(bill=bill).product_id, self.widget.id)

    def test_a_booked_bill_cannot_go_back_to_draft(self):
        bill = self._bill()
        res = self.client.put(f"/api/v1/bills/{bill.id}/", self._edit_payload(bill, status="draft"), format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        res = self.client.patch(f"/api/v1/bills/{bill.id}/", {"status": "draft"}, format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        res = self.client.patch(f"/api/v1/bills/{bill.id}/", {"tax_amount": "10"}, format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.RECEIVED)
        self.assertEqual(bill.tax_amount, D("75"))

    def test_a_draft_can_be_marked_received_by_patch(self):
        bill = self._bill(status="draft")
        res = self.client.patch(f"/api/v1/bills/{bill.id}/", {"status": "received"}, format="json")
        self.assertEqual(res.status_code, 200, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.RECEIVED)

    def test_a_draft_can_still_be_fully_edited(self):
        bill = self._bill(status="draft")
        res = self.client.put(f"/api/v1/bills/{bill.id}/", self._edit_payload(
            bill, items=[{"description": "Widgets", "quantity": 10, "unit_cost": 120}], tax_amount="90"),
            format="json")
        self.assertEqual(res.status_code, 200, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.total_amount, D("1290"))

    # --- approval -----------------------------------------------------------

    def _second_admin(self):
        from apps.payroll.test_track_a import _make_user as mk_user
        from apps.tenancy.models import Membership
        Membership.objects.create(user=mk_user("billvoid_admin2@example.com"), organisation=self.org,
                                  role="admin", is_active=True)

    def test_entering_a_bill_as_approved_follows_the_approval_rule(self):
        self._second_admin()
        payload = self._edit_payload(Bill(status="approved"))
        res = self.client.post("/api/v1/bills/", payload, format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        self.assertIn("another person can approve", res.json()["error"])
        self.assertFalse(Bill.objects.filter(organisation=self.org).exists())

        bill = self._bill(status="draft")
        res = self.client.put(f"/api/v1/bills/{bill.id}/", self._edit_payload(bill, status="approved"),
                              format="json")
        self.assertEqual(res.status_code, 400, res.content[:300])
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.DRAFT)

    def test_a_sole_owner_can_still_enter_a_bill_as_approved(self):
        res = self.client.post("/api/v1/bills/", self._edit_payload(Bill(status="approved")), format="json")
        self.assertEqual(res.status_code, 201, res.content[:300])
        bill = Bill.objects.get(id=res.data["id"])
        self.assertEqual(bill.status, Bill.APPROVED)
        self.assertEqual(bill.approved_by_id, self.user.id)
        self.assertEqual(bal(self.org, "2001"), D("1075"))   # booked once
