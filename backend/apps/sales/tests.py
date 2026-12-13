"""Tests for sales: invoice CRUD, payment, proforma, sale returns."""

from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.customers.models import Customer
from apps.inventory.models import Product, Warehouse
from apps.sales.models import Invoice
from apps.tenancy.services import OrganisationService


def _make_user(email="sales_owner@example.com"):
    return User.objects.create_user(
        email=email, password="TestPass123!",
        first_name="Sales", last_name="Owner", is_verified=True,
    )


def _make_org(user, name="Sales Org"):
    return OrganisationService.create_organisation(
        name=name, owner=user, extra={"currency": "NGN", "country": "NG"},
    )


def _auth_client(user, org):
    client = APIClient()
    refresh = RefreshToken.for_user(user)
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}",
        HTTP_X_ORGANISATION_ID=str(org.id),
    )
    return client


def _make_customer(org):
    return Customer.objects.create(
        organisation=org, code="C001", name="Walk-in Customer",
    )


def _make_product(org):
    return Product.objects.create(
        organisation=org, sku="P001", name="Test Product",
        product_type="service",   # service skips inventory movements
        cost_price=500, selling_price=1000, unit_of_measure="unit", is_taxable=False,
    )


def _make_warehouse(org):
    return Warehouse.objects.create(organisation=org, name="Main", is_default=True)


class InvoiceCreateTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.org = _make_org(self.user)
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.product = _make_product(self.org)
        self.warehouse = _make_warehouse(self.org)

    def _payload(self, **overrides):
        base = {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "items": [
                {
                    "product_id": str(self.product.id),
                    "quantity": 2,
                    "unit_price": "1000.00",
                }
            ],
        }
        base.update(overrides)
        return base

    def test_create_invoice_success(self):
        res = self.client.post("/api/v1/sales/invoices/", self._payload(), format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        self.assertTrue(Invoice.objects.filter(organisation=self.org).exists())

    def test_create_invoice_generates_number(self):
        res = self.client.post("/api/v1/sales/invoices/", self._payload(), format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        invoice = Invoice.objects.filter(organisation=self.org).first()
        self.assertIsNotNone(invoice.invoice_number)

    def test_invoice_number_unique_per_org(self):
        """Two invoices in the same org must get different numbers."""
        res1 = self.client.post("/api/v1/sales/invoices/", self._payload(), format="json")
        res2 = self.client.post("/api/v1/sales/invoices/", self._payload(), format="json")
        self.assertIn(res1.status_code, [200, 201], msg=str(res1.data))
        self.assertIn(res2.status_code, [200, 201], msg=str(res2.data))
        nums = list(Invoice.objects.filter(organisation=self.org).values_list("invoice_number", flat=True))
        self.assertEqual(len(nums), len(set(nums)))

    def test_create_invoice_missing_items_rejected(self):
        payload = self._payload()
        payload["items"] = []
        res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(res.status_code, [400, 422])

    def test_create_proforma_invoice(self):
        payload = self._payload()
        payload["is_proforma"] = True
        res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        invoice = Invoice.objects.filter(organisation=self.org).first()
        self.assertEqual(invoice.status, Invoice.Status.PROFORMA)

    def test_split_payment_records_multiple_tenders(self):
        """POS split payment: a credit invoice paid part cash + part transfer is
        recorded as two tenders and fully settled."""
        payload = self._payload(payment_method="credit")
        res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        inv = Invoice.objects.filter(organisation=self.org).latest("created_at")
        total = float(inv.total_amount)
        half = round(total / 2, 2)
        rest = round(total - half, 2)
        pay = self.client.post(f"/api/v1/sales/invoices/{inv.id}/pay_split/", {
            "tenders": [
                {"amount": half, "method": "cash"},
                {"amount": rest, "method": "bank_transfer"},
            ],
        }, format="json")
        self.assertEqual(pay.status_code, 201, msg=str(pay.data))
        self.assertEqual(len(pay.data["payments"]), 2)
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PAID)
        self.assertEqual(float(inv.amount_due), 0.0)

    def test_create_invoice_in_locked_period_returns_clear_message(self):
        """POS/sale into a LOCKED period must return a clear 'locked' message, not the
        opaque 'An unexpected error occurred' toast (the reported POS bug)."""
        from apps.accounting.models import FinancialPeriod
        from django.utils import timezone
        now = timezone.now()
        FinancialPeriod.objects.create(
            organisation=self.org, year=now.year, month=now.month, is_locked=True,
        )
        res = self.client.post("/api/v1/sales/invoices/", self._payload(), format="json")
        self.assertEqual(res.status_code, 422, msg=str(res.data))
        body = str(res.data).lower()
        self.assertIn("locked", body)
        self.assertNotIn("unexpected error", body)


class InvoiceRetrieveTests(TestCase):
    def setUp(self):
        self.user = _make_user("sales_get@example.com")
        self.org = _make_org(self.user, "Sales Get Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.product = _make_product(self.org)
        self.warehouse = _make_warehouse(self.org)

    def _create_invoice(self):
        payload = {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "500.00"}],
        }
        res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        return res.data["id"]

    def test_list_invoices(self):
        self._create_invoice()
        res = self.client.get("/api/v1/sales/invoices/")
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertGreater(len(data), 0)

    def test_retrieve_invoice_detail(self):
        inv_id = self._create_invoice()
        res = self.client.get(f"/api/v1/sales/invoices/{inv_id}/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["id"], inv_id)

    def test_other_org_cannot_access_invoice(self):
        inv_id = self._create_invoice()
        other_user = _make_user("other_sales@example.com")
        other_org = _make_org(other_user, "Other Sales Org")
        c = _auth_client(other_user, other_org)
        res = c.get(f"/api/v1/sales/invoices/{inv_id}/")
        self.assertIn(res.status_code, [403, 404])


class InvoicePaymentTests(TestCase):
    def setUp(self):
        self.user = _make_user("pay_owner@example.com")
        self.org = _make_org(self.user, "Pay Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.product = _make_product(self.org)
        self.warehouse = _make_warehouse(self.org)

    def _create_unpaid_invoice(self):
        payload = {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "amount_paid": "0.00",
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "1000.00"}],
        }
        res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        return res.data["id"]

    def test_pay_invoice(self):
        inv_id = self._create_unpaid_invoice()
        res = self.client.post(
            f"/api/v1/sales/invoices/{inv_id}/pay/",
            {"amount": "1000.00", "method": "cash"},
            format="json",
        )
        self.assertIn(res.status_code, [200, 201])

    def test_void_invoice(self):
        inv_id = self._create_unpaid_invoice()
        res = self.client.post(f"/api/v1/sales/invoices/{inv_id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertIn(res.status_code, [200, 204])


class ProformaConfirmTests(TestCase):
    def setUp(self):
        self.user = _make_user("proforma_owner@example.com")
        self.org = _make_org(self.user, "Proforma Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.product = _make_product(self.org)
        self.warehouse = _make_warehouse(self.org)

    def test_confirm_proforma_becomes_invoice(self):
        payload = {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "is_proforma": True,
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "800.00"}],
        }
        create_res = self.client.post("/api/v1/sales/invoices/", payload, format="json")
        self.assertIn(create_res.status_code, [200, 201])
        inv_id = create_res.data["id"]

        confirm_res = self.client.post(f"/api/v1/sales/invoices/{inv_id}/confirm_proforma/")
        self.assertIn(confirm_res.status_code, [200, 201])
        invoice = Invoice.objects.get(id=inv_id)
        self.assertNotEqual(invoice.status, Invoice.Status.PROFORMA)


class InvoiceStatusBypassTests(TestCase):
    """
    Finding M-1.

    InvoiceViewSet.update allows `status` in ALLOWED_FIELDS and blocked only
    PAID and VOIDED. CONFIRMED was not blocked, so a proforma could be promoted
    to a confirmed sale by PATCH — skipping confirm_proforma entirely, which is
    the only path that deducts stock via InventoryService.record_movement.

    Result: a confirmed sale with inventory never reduced. The stock ledger and
    the sales ledger disagree, and nothing surfaces the discrepancy.
    """

    def setUp(self):
        from datetime import date
        from decimal import Decimal

        self.user = _make_user("invstatus_owner@example.com")
        self.org = _make_org(self.user, "Inv Status Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.product = _make_product(self.org)
        self.invoice = Invoice.objects.create(
            organisation=self.org, customer=self.customer, warehouse=self.warehouse,
            invoice_number="INV-STATUS-1", status=Invoice.Status.PROFORMA,
            issue_date=date.today(), due_date=date.today(),
            subtotal=Decimal("100"), total_amount=Decimal("100"), created_by=self.user,
        )

    def _patch(self, payload):
        return self.client.patch(
            f"/api/v1/sales/invoices/{self.invoice.id}/", payload, format="json",
        )

    def test_cannot_confirm_via_patch(self):
        res = self._patch({"status": Invoice.Status.CONFIRMED})
        self.assertIn(
            res.status_code, (400, 422),
            "PATCH promoted a proforma to confirmed, skipping the stock "
            "deduction in confirm_proforma (M-1)",
        )
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PROFORMA)

    def test_cannot_set_partially_paid_via_patch(self):
        res = self._patch({"status": Invoice.Status.PARTIALLY_PAID})
        self.assertIn(res.status_code, (400, 422))
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PROFORMA)

    def test_existing_paid_and_voided_guards_still_hold(self):
        """Regression cover for the guard that was already there."""
        for bad in (Invoice.Status.PAID, Invoice.Status.VOIDED):
            with self.subTest(status=bad):
                res = self._patch({"status": bad})
                self.assertIn(res.status_code, (400, 422))
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.status, Invoice.Status.PROFORMA)

    def test_can_still_edit_metadata(self):
        res = self._patch({"notes": "Customer asked to hold"})
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.notes, "Customer asked to hold")

    def test_a_confirmed_sale_cannot_be_set_back_to_draft(self):
        """Set back to draft, a confirmed sale could be deleted with its stock and ledger
        entries left behind; overdue, credit and returned are worked out, not typed."""
        Invoice.objects.filter(pk=self.invoice.pk).update(status=Invoice.Status.CONFIRMED)
        for bad in (Invoice.Status.DRAFT, Invoice.Status.PROFORMA, Invoice.Status.OVERDUE,
                    Invoice.Status.CREDIT, Invoice.Status.RETURNED):
            with self.subTest(status=bad):
                res = self._patch({"status": bad})
                self.assertEqual(res.status_code, 422, res.content[:300])
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.status, Invoice.Status.CONFIRMED)

    def test_a_proforma_can_still_switch_to_draft_and_back(self):
        res = self._patch({"status": Invoice.Status.DRAFT})
        self.assertEqual(res.status_code, 200, res.content[:300])
        res = self._patch({"status": Invoice.Status.PROFORMA})
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PROFORMA)


class ProductHistoryOpeningBalanceTests(TestCase):
    """
    /sales/invoices/product_history/ must show a product's opening balance,
    not just its sales — otherwise there is no way to see where a stock count
    started. The opening row must be dated from the take-on's JournalEntry
    (the date the user specified), not from StockMovement.created_at (the date
    it happened to be recorded, which can be weeks later for a backdated
    take-on).
    """

    def setUp(self):
        from decimal import Decimal
        self.user = _make_user("history_owner@example.com")
        self.org = _make_org(self.user, "History Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.product = Product.objects.create(
            organisation=self.org, sku="HIST-1", name="History Item",
            product_type="physical", cost_price=Decimal("500"),
            selling_price=Decimal("1000"), unit_of_measure="unit",
        )

    def test_opening_balance_row_uses_journal_entry_date_not_created_at(self):
        from apps.accounting.services import AccountingService
        AccountingService.set_item_opening_balance(
            self.org, self.product, self.warehouse, quantity="20",
            unit_cost="500", as_of_date="2026-01-01", created_by=self.user,
        )
        res = self.client.get(
            "/api/v1/sales/invoices/product_history/", {"product_id": str(self.product.id)},
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        results = res.data["results"]
        opening = [r for r in results if r["status"] == "opening"]
        self.assertEqual(len(opening), 1, msg=results)
        row = opening[0]
        # Backdated to 2026-01-01 — must NOT show today's date (created_at).
        self.assertEqual(row["issue_date"], "2026-01-01")
        self.assertEqual(row["quantity"], "20.00")
        self.assertEqual(row["unit_price"], "500.0000")
        self.assertEqual(row["warehouse"], "Main")
        self.assertEqual(row["invoice_number"], "Opening Balance")

    def test_opening_balance_and_sale_both_appear(self):
        from apps.accounting.services import AccountingService
        AccountingService.set_item_opening_balance(
            self.org, self.product, self.warehouse, quantity="20",
            unit_cost="500", as_of_date="2026-01-01", created_by=self.user,
        )
        res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer_id": str(self.customer.id),
                "warehouse_id": str(self.warehouse.id),
                "payment_method": "cash",
                "items": [{"product_id": str(self.product.id), "quantity": 3, "unit_price": "1000.00"}],
            },
            format="json",
        )
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))

        res = self.client.get(
            "/api/v1/sales/invoices/product_history/", {"product_id": str(self.product.id)},
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        results = res.data["results"]
        statuses = [r["status"] for r in results]
        self.assertIn("opening", statuses)
        self.assertTrue(any(s != "opening" for s in statuses), msg=results)

    def test_reposted_opening_balance_updates_row_not_duplicates(self):
        """Correcting the opening qty must show ONE current row, not a growing history."""
        from apps.accounting.services import AccountingService
        AccountingService.set_item_opening_balance(
            self.org, self.product, self.warehouse, quantity="20",
            unit_cost="500", as_of_date="2026-01-01", created_by=self.user,
        )
        AccountingService.set_item_opening_balance(
            self.org, self.product, self.warehouse, quantity="35",
            unit_cost="500", as_of_date="2026-01-05", created_by=self.user,
        )
        res = self.client.get(
            "/api/v1/sales/invoices/product_history/", {"product_id": str(self.product.id)},
        )
        opening = [r for r in res.data["results"] if r["status"] == "opening"]
        self.assertEqual(len(opening), 1, msg=opening)
        self.assertEqual(opening[0]["quantity"], "35.00")
        self.assertEqual(opening[0]["issue_date"], "2026-01-05")

    def test_no_opening_balance_means_no_synthetic_row(self):
        res = self.client.get(
            "/api/v1/sales/invoices/product_history/", {"product_id": str(self.product.id)},
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["results"], [])

    def test_date_filter_applies_to_opening_row(self):
        from apps.accounting.services import AccountingService
        AccountingService.set_item_opening_balance(
            self.org, self.product, self.warehouse, quantity="20",
            unit_cost="500", as_of_date="2026-01-01", created_by=self.user,
        )
        res = self.client.get(
            "/api/v1/sales/invoices/product_history/",
            {"product_id": str(self.product.id), "date_from": "2026-02-01"},
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["results"], [])


class TaxInclusiveExclusiveTests(TestCase):
    """
    Product.tax_type — the reviewer's "specify if each item is tax exclusive
    or inclusive" request. Exclusive is the default and must reproduce every
    existing product's current math exactly; inclusive must back the tax OUT
    of the price instead of adding it on top, while the customer-facing total
    stays what they were quoted either way.
    """

    def setUp(self):
        from apps.tax.models import TaxClass
        self.user = _make_user("taxtype@example.com")
        self.org = _make_org(self.user, "Tax Type Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.vat = TaxClass.objects.create(organisation=self.org, name="VAT 15%", rate=Decimal("15"))

    def _sale(self, product, unit_price):
        res = self.client.post("/api/v1/sales/invoices/", {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "items": [{"product_id": str(product.id), "quantity": 1, "unit_price": unit_price}],
        }, format="json")
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        return Invoice.objects.get(id=res.data["id"])

    def test_exclusive_is_the_default_and_matches_prior_behaviour(self):
        p = Product.objects.create(
            organisation=self.org, sku="TT-EXCL", name="Exclusive Item",
            product_type="service", cost_price=0, selling_price=1000,
            is_taxable=True, tax_class=self.vat,
        )
        self.assertEqual(p.tax_type, "exclusive")
        invoice = self._sale(p, "1000.00")
        item = invoice.items.first()
        self.assertAlmostEqual(float(item.tax_amount), 150.0, places=2)   # 15% added on top
        self.assertAlmostEqual(float(item.line_total), 1150.0, places=2)  # 1000 + 150

    def test_inclusive_backs_tax_out_of_the_price(self):
        p = Product.objects.create(
            organisation=self.org, sku="TT-INCL", name="Inclusive Item",
            product_type="service", cost_price=0, selling_price=1150,
            is_taxable=True, tax_class=self.vat, tax_type="inclusive",
        )
        invoice = self._sale(p, "1150.00")
        item = invoice.items.first()
        # 1150 already contains 15% VAT → true tax is 1150 × 15/115 = 150.
        self.assertAlmostEqual(float(item.tax_amount), 150.0, places=2)
        # Customer is charged exactly what was quoted — not 1150 + more tax.
        self.assertAlmostEqual(float(item.line_total), 1150.0, places=2)

    def test_inclusive_invoice_total_is_the_price_not_price_plus_vat_again(self):
        """
        Regression: the line was right but the invoice total was
        subtotal − discount + tax, which adds an inclusive line's VAT a second
        time. A 1,150 shelf price billed 1,300; paying 1,150 left 150 "owed",
        and the journal credited 1,150 to revenue with a phantom receivable.
        """
        from apps.accounting.models import JournalEntry
        p = Product.objects.create(
            organisation=self.org, sku="TT-INCL-TOT", name="Inclusive Total",
            product_type="service", cost_price=0, selling_price=1150,
            is_taxable=True, tax_class=self.vat, tax_type="inclusive",
        )
        res = self.client.post("/api/v1/sales/invoices/", {
            "warehouse_id": str(self.warehouse.id), "payment_method": "cash",
            "items": [{"product_id": str(p.id), "quantity": 1}],
            "amount_paid": "1150.00",
        }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        invoice = Invoice.objects.get(id=res.data["id"])
        self.assertEqual(invoice.total_amount, Decimal("1150"))
        self.assertEqual(invoice.tax_amount, Decimal("150"))
        self.assertEqual(invoice.amount_due, Decimal("0"))
        self.assertEqual(invoice.status, Invoice.Status.PAID)

        entry = JournalEntry.objects.get(organisation=self.org, source_type="sale", source_ref=str(invoice.id))
        revenue = sum(l.credit for l in entry.lines.all() if l.account.account_type == "revenue")
        self.assertEqual(revenue, Decimal("1000"))

    def test_inclusive_and_exclusive_agree_on_the_customer_facing_total_but_split_differently(self):
        """Same price, same rate — inclusive and exclusive must charge the
        customer differently (that's the whole point), not just relabel the
        same numbers."""
        excl = Product.objects.create(
            organisation=self.org, sku="TT-CMP-E", name="Compare Exclusive",
            product_type="service", cost_price=0, selling_price=1000,
            is_taxable=True, tax_class=self.vat,
        )
        incl = Product.objects.create(
            organisation=self.org, sku="TT-CMP-I", name="Compare Inclusive",
            product_type="service", cost_price=0, selling_price=1000,
            is_taxable=True, tax_class=self.vat, tax_type="inclusive",
        )
        excl_invoice = self._sale(excl, "1000.00")
        incl_invoice = self._sale(incl, "1000.00")
        self.assertAlmostEqual(float(excl_invoice.items.first().line_total), 1150.0, places=2)
        self.assertAlmostEqual(float(incl_invoice.items.first().line_total), 1000.0, places=2)

    def test_inclusive_with_no_tax_class_behaves_like_untaxed(self):
        """A product marked inclusive but not actually taxable must not divide
        by a zero-or-missing rate or otherwise blow up."""
        p = Product.objects.create(
            organisation=self.org, sku="TT-NOTAX", name="No Tax Item",
            product_type="service", cost_price=0, selling_price=500,
            is_taxable=False, tax_type="inclusive",
        )
        invoice = self._sale(p, "500.00")
        item = invoice.items.first()
        self.assertAlmostEqual(float(item.tax_amount), 0.0, places=2)
        self.assertAlmostEqual(float(item.line_total), 500.0, places=2)


class InvoiceShippingJournalBalanceTests(TestCase):
    """
    Regression: an invoice carrying a delivery/shipping charge must post a
    BALANCED journal whether or not any line item overrides its own Sales/COGS
    GL account.

    post_sale_journal has two revenue paths. The default one credits a single
    `revenue` figure (total - tax) which already contains the shipping. The
    per-item-override path instead rebuilds revenue from per-item buckets of
    `line_total - tax_amount` — item values only, with no item owning the
    shipping. The debit side stayed at the full `total_amount` either way, so
    the override path came up short by exactly the shipping amount and
    post_journal_entry (which rejects anything off by more than 0.01) threw,
    failing the whole invoice.
    """

    def setUp(self):
        from apps.accounting.models import Account
        self.user = _make_user("shipgl@example.com")
        self.org = _make_org(self.user, "Shipping GL Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.custom_revenue = Account.objects.create(
            organisation=self.org, code="4097", name="Consulting Revenue",
            account_type="income", normal_balance="credit",
        )

    def _sale_with_shipping(self, product, shipping="2500.00"):
        res = self.client.post("/api/v1/sales/invoices/", {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "shipping_amount": shipping,
            "items": [{"product_id": str(product.id), "quantity": 1, "unit_price": "10000.00"}],
        }, format="json")
        return res

    def _assert_journal_balances(self, invoice):
        from apps.accounting.models import JournalEntry
        entry = JournalEntry.objects.filter(
            organisation=self.org, source_type="sale", source_ref=str(invoice.id),
        ).first()
        self.assertIsNotNone(entry, "Sale journal was never posted")
        debits = sum(Decimal(str(line.debit)) for line in entry.lines.all())
        credits = sum(Decimal(str(line.credit)) for line in entry.lines.all())
        self.assertEqual(debits, credits, f"Journal imbalanced: DR {debits} vs CR {credits}")
        return entry, debits

    def test_shipping_posts_balanced_without_any_item_override(self):
        """The path that always worked — guards against regressing it."""
        p = Product.objects.create(
            organisation=self.org, sku="SHIP-NOOVR", name="Plain Item",
            product_type="service", cost_price=0, selling_price=10000,
        )
        res = self._sale_with_shipping(p)
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        invoice = Invoice.objects.get(id=res.data["id"])
        self.assertEqual(Decimal(str(invoice.shipping_amount)), Decimal("2500.00"))
        _, debits = self._assert_journal_balances(invoice)
        self.assertEqual(debits, Decimal(str(invoice.total_amount)))

    def test_shipping_posts_balanced_when_an_item_overrides_its_sales_account(self):
        """The bug. Before the fix this raised 'Journal entry imbalanced' and
        the invoice failed to post at all."""
        p = Product.objects.create(
            organisation=self.org, sku="SHIP-OVR", name="Overridden Item",
            product_type="service", cost_price=0, selling_price=10000,
            sales_account=self.custom_revenue,
        )
        res = self._sale_with_shipping(p)
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        invoice = Invoice.objects.get(id=res.data["id"])
        entry, debits = self._assert_journal_balances(invoice)
        self.assertEqual(debits, Decimal(str(invoice.total_amount)))

        # The item's own revenue went to its override; the shipping did not —
        # it lands on the org default, exactly where the non-override path puts it.
        by_account = {line.account.code: Decimal(str(line.credit)) for line in entry.lines.all() if line.credit}
        self.assertEqual(by_account.get("4097"), Decimal("10000.0000"))
        self.assertNotIn(Decimal("12500.0000"), by_account.values())

    def test_no_shipping_with_override_is_unchanged(self):
        """Zero shipping must not invent an empty revenue bucket."""
        p = Product.objects.create(
            organisation=self.org, sku="SHIP-ZERO", name="No Shipping Item",
            product_type="service", cost_price=0, selling_price=10000,
            sales_account=self.custom_revenue,
        )
        res = self._sale_with_shipping(p, shipping="0")
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        invoice = Invoice.objects.get(id=res.data["id"])
        entry, _ = self._assert_journal_balances(invoice)
        credit_codes = [line.account.code for line in entry.lines.all() if line.credit]
        self.assertEqual(credit_codes.count("4097"), 1)


class ShippingIncomeAccountMappingTests(TestCase):
    """
    C6/C6b: delivery/shipping income has its own GL account, kept separate from
    plain product/service revenue on the income statement. Since 0.4.3 every
    organisation has Delivery Income (4090) mapped by default; an organisation
    may map its own, and one with no such account at all keeps shipping bundled
    into plain revenue — no GLAccountNotConfigured is ever raised for this
    optional role.
    """

    def setUp(self):
        from apps.accounting.models import Account
        self.user = _make_user("shipacct@example.com")
        self.org = _make_org(self.user, "Shipping Account Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.plain_product = Product.objects.create(
            organisation=self.org, sku="SHIPACCT-PLAIN", name="Plain Item", is_taxable=False,
            product_type="service", cost_price=0, selling_price=10000,
        )
        self.custom_revenue = Account.objects.create(
            organisation=self.org, code="4095", name="Consulting Revenue",
            account_type="income", normal_balance="credit",
        )
        self.override_product = Product.objects.create(
            organisation=self.org, sku="SHIPACCT-OVR", name="Overridden Item", is_taxable=False,
            product_type="service", cost_price=0, selling_price=10000,
            sales_account=self.custom_revenue,
        )

    def _default_revenue_account(self):
        from apps.accounting.services import AccountMappingService
        return AccountMappingService.resolve(self.org, "revenue_account")

    def _sale_with_shipping(self, product, shipping="2500.00"):
        res = self.client.post("/api/v1/sales/invoices/", {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "cash",
            "shipping_amount": shipping,
            "items": [{"product_id": str(product.id), "quantity": 1, "unit_price": "10000.00"}],
        }, format="json")
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        return Invoice.objects.get(id=res.data["id"])

    def _journal_credits_by_code(self, invoice):
        from apps.accounting.models import JournalEntry
        entry = JournalEntry.objects.get(
            organisation=self.org, source_type="sale", source_ref=str(invoice.id),
        )
        debits = sum(Decimal(str(l.debit)) for l in entry.lines.all())
        credits = sum(Decimal(str(l.credit)) for l in entry.lines.all())
        self.assertEqual(debits, credits, f"Journal imbalanced: DR {debits} vs CR {credits}")
        return {l.account.code: Decimal(str(l.credit)) for l in entry.lines.all() if l.credit}

    def _remove_delivery_income_account(self):
        """An organisation with no Delivery Income account at all (and none mapped)."""
        from apps.accounting.models import Account, AccountMapping
        AccountMapping.objects.filter(organisation=self.org).update(shipping_income_account=None)
        Account.objects.filter(organisation=self.org, code="4090").delete()

    def test_delivery_posts_to_delivery_income_by_default(self):
        """0.4.3: every organisation has Delivery Income (4090) mapped; delivery is its own income line."""
        invoice = self._sale_with_shipping(self.plain_product)
        revenue = self._default_revenue_account()
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(revenue.code), Decimal("10000.0000"))       # the item only
        self.assertEqual(by_code.get("4090"), Decimal("2500.0000"))              # delivery, separate
        self.assertEqual(len(by_code), 2)

    def test_delivery_with_an_item_override_still_posts_to_delivery_income(self):
        invoice = self._sale_with_shipping(self.override_product)
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(self.custom_revenue.code), Decimal("10000.0000"))
        self.assertEqual(by_code.get("4090"), Decimal("2500.0000"))

    def test_with_no_delivery_account_at_all_shipping_still_bundles_into_plain_revenue(self):
        """An organisation that has no Delivery Income account (deleted, nothing mapped): no
        GLAccountNotConfigured for this optional role, delivery stays in plain revenue as before."""
        self._remove_delivery_income_account()
        invoice = self._sale_with_shipping(self.plain_product)
        revenue = self._default_revenue_account()
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(revenue.code), Decimal("12500.0000"))  # 10000 item + 2500 shipping
        self.assertEqual(len(by_code), 1)  # exactly one revenue-side credit line

    def test_with_no_delivery_account_and_an_item_override_shipping_lands_on_plain_revenue(self):
        """Regression for the Phase-0 fix — must survive untouched."""
        self._remove_delivery_income_account()
        invoice = self._sale_with_shipping(self.override_product)
        revenue = self._default_revenue_account()
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(self.custom_revenue.code), Decimal("10000.0000"))
        self.assertEqual(by_code.get(revenue.code), Decimal("2500.0000"))

    def test_mapped_shipping_posts_to_its_own_account_separately(self):
        from apps.accounting.models import Account
        from apps.accounting.services import AccountMappingService
        shipping_acct = Account.objects.create(
            organisation=self.org, code="4200", name="Delivery Income",
            account_type="income", normal_balance="credit",
        )
        mapping = AccountMappingService.get_or_create_mapping(self.org)
        mapping.shipping_income_account = shipping_acct
        mapping.save(update_fields=["shipping_income_account"])

        invoice = self._sale_with_shipping(self.plain_product)
        revenue = self._default_revenue_account()
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(revenue.code), Decimal("10000.0000"))       # item only
        self.assertEqual(by_code.get(shipping_acct.code), Decimal("2500.0000"))  # shipping, separate

    def test_mapped_shipping_with_item_override_still_uses_the_dedicated_account(self):
        from apps.accounting.models import Account
        from apps.accounting.services import AccountMappingService
        shipping_acct = Account.objects.create(
            organisation=self.org, code="4201", name="Delivery Income",
            account_type="income", normal_balance="credit",
        )
        mapping = AccountMappingService.get_or_create_mapping(self.org)
        mapping.shipping_income_account = shipping_acct
        mapping.save(update_fields=["shipping_income_account"])

        invoice = self._sale_with_shipping(self.override_product)
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(by_code.get(self.custom_revenue.code), Decimal("10000.0000"))
        self.assertEqual(by_code.get(shipping_acct.code), Decimal("2500.0000"))

    def test_zero_shipping_never_posts_an_empty_line_either_way(self):
        invoice = self._sale_with_shipping(self.plain_product, shipping="0")
        by_code = self._journal_credits_by_code(invoice)
        self.assertEqual(len(by_code), 1)


class EditInvoiceShippingAndVatTests(TestCase):
    """
    C4: editing an invoice can now change its shipping amount (previously
    edit_lines silently carried the old value forward no matter what the
    request sent), and VAT keeps recomputing correctly through an edit — the
    calculation was already correct server-side, this only confirms it still
    is now that shipping_amount flows through the same call.
    """

    def setUp(self):
        from apps.tax.models import TaxClass
        self.user = _make_user("editship@example.com")
        self.org = _make_org(self.user, "Edit Shipping Org")
        self.client = _auth_client(self.user, self.org)
        self.customer = _make_customer(self.org)
        self.warehouse = _make_warehouse(self.org)
        self.vat = TaxClass.objects.create(organisation=self.org, name="VAT 15%", rate=Decimal("15"))
        self.product = Product.objects.create(
            organisation=self.org, sku="EDITSHIP-1", name="Taxable Item",
            product_type="service", cost_price=0, selling_price=1000,
            is_taxable=True, tax_class=self.vat,
        )

    def _create_invoice(self, shipping="1000.00"):
        res = self.client.post("/api/v1/sales/invoices/", {
            "customer_id": str(self.customer.id),
            "warehouse_id": str(self.warehouse.id),
            "payment_method": "credit",
            "shipping_amount": shipping,
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "1000.00"}],
        }, format="json")
        self.assertIn(res.status_code, (200, 201), msg=str(res.data))
        return Invoice.objects.get(id=res.data["id"])

    def _edit(self, invoice, **overrides):
        payload = {
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "1000.00", "discount_percent": 0}],
        }
        payload.update(overrides)
        return self.client.patch(f"/api/v1/sales/invoices/{invoice.id}/edit_lines/", payload, format="json")

    def test_editing_shipping_amount_changes_it_and_the_total(self):
        invoice = self._create_invoice(shipping="1000.00")
        res = self._edit(invoice, shipping_amount="3000.00")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        invoice.refresh_from_db()
        self.assertEqual(Decimal(str(invoice.shipping_amount)), Decimal("3000.00"))
        # 1000 item + 150 VAT (15%) + 3000 shipping + 450 VAT on the delivery (15%, follows the goods)
        self.assertEqual(Decimal(str(invoice.shipping_tax_amount)), Decimal("450.00"))
        self.assertEqual(Decimal(str(invoice.total_amount)), Decimal("4600.00"))

    def test_omitting_shipping_amount_leaves_it_unchanged(self):
        """Any OTHER caller of update_sale (none exist yet, but the contract
        matters) must not have shipping silently zeroed just by not mentioning it."""
        invoice = self._create_invoice(shipping="1000.00")
        payload = {
            "items": [{"product_id": str(self.product.id), "quantity": 1, "unit_price": "1000.00", "discount_percent": 0}],
        }
        res = self.client.patch(f"/api/v1/sales/invoices/{invoice.id}/edit_lines/", payload, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        invoice.refresh_from_db()
        self.assertEqual(Decimal(str(invoice.shipping_amount)), Decimal("1000.00"))

    def test_explicit_zero_clears_shipping(self):
        invoice = self._create_invoice(shipping="1000.00")
        res = self._edit(invoice, shipping_amount="0")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        invoice.refresh_from_db()
        self.assertEqual(Decimal(str(invoice.shipping_amount)), Decimal("0"))

    def test_vat_recomputes_correctly_through_an_edit(self):
        invoice = self._create_invoice(shipping="0")
        res = self._edit(
            invoice, shipping_amount="0",
            items=[{"product_id": str(self.product.id), "quantity": 2, "unit_price": "1000.00", "discount_percent": 0}],
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        invoice.refresh_from_db()
        # 2000 subtotal, 15% VAT = 300
        self.assertEqual(Decimal(str(invoice.tax_amount)), Decimal("300.0000"))
        self.assertEqual(Decimal(str(invoice.total_amount)), Decimal("2300.0000"))
