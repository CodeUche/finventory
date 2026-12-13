"""
The default VAT rule (tax adviser ruling): business not charging VAT: 0. Product
unticked: 0. Ticked with a class: the class rate (0 for zero-rated/exempt).
Ticked with no class: 7.5%. A rate given on the line still wins.
"""

from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.db import connection

from apps.accounting.tests import _upgrade_to_business
from apps.inventory.models import Product
from apps.purchases.models import PurchaseOrder
from apps.sales.models import Invoice
from apps.sales.services import SaleService
from apps.sales.test_new_sale_and_invoice import Base, _client, _user
from apps.suppliers.models import Supplier
from apps.tax.models import TaxClass
from apps.tenancy.services import OrganisationService

D = Decimal


class DefaultVatBase(Base):
    def product(self, price="10000", **kw):
        n = Product.objects.filter(organisation=self.org).count()
        return Product.objects.create(
            organisation=self.org, sku=f"V{n}", name=f"VAT {n}", product_type="service",
            cost_price=0, selling_price=D(price), unit_of_measure="unit", **kw,
        )

    def sell(self, product, quantity=1, **line):
        item = {"product_id": str(product.id), "quantity": quantity,
                "unit_price": str(product.selling_price), **line}
        return self.ok(items=[item], amount_paid="0", payment_method="credit")

    def assert_money(self, invoice, tax, total):
        self.assertEqual((invoice.tax_amount, invoice.total_amount), (D(tax), D(total)))

    def vat_class(self, treatment):
        return TaxClass.objects.get(organisation=self.org, treatment=treatment)


class NoClassRule(DefaultVatBase):
    def test_exclusive_adds_seven_and_a_half(self):
        self.assert_money(self.sell(self.product()), "750.00", "10750.00")

    def test_inclusive_takes_it_out_of_the_price(self):
        inv = self.sell(self.product("10750", tax_type="inclusive"))
        self.assert_money(inv, "750.00", "10750.00")

    def test_quantity_and_discount(self):
        inv = self.sell(self.product(), quantity=2, discount_percent="10")
        self.assertEqual(inv.subtotal - inv.discount_amount, D("18000.00"))
        self.assert_money(inv, "1350.00", "19350.00")

    def test_rounding_to_the_kobo(self):
        self.assert_money(self.sell(self.product("0.10")), "0.01", "0.11")

    def test_zero_price(self):
        self.assert_money(self.sell(self.product("0")), "0", "0")

    def test_unticked_is_zero(self):
        self.assert_money(self.sell(self.product(is_taxable=False)), "0", "10000")

    def test_business_not_charging_vat_is_zero(self):
        self.org.charges_vat = False
        self.org.save(update_fields=["charges_vat"])
        self.assert_money(self.sell(self.product()), "0", "10000")
        self.assert_money(self.sell(self.product(), tax_rate="7.5"), "0", "10000")

    def test_zero_rated_and_exempt_classes_are_zero(self):
        for treatment in ("zero_rated", "exempt"):
            cls = self.vat_class(treatment)
            self.assert_money(self.sell(self.product(tax_class=cls)), "0", "10000")
            # even if somebody typed a rate on the class
            TaxClass.objects.filter(pk=cls.pk).update(rate=D("7.5"))
            self.assert_money(self.sell(self.product(tax_class=cls)), "0", "10000")
            self.assert_money(self.sell(self.product(), tax_class_id=str(cls.id)), "0", "10000")

    def test_class_rate_wins_over_the_default(self):
        cls = TaxClass.objects.create(organisation=self.org, name="Luxury", rate=D("10"))
        self.assert_money(self.sell(self.product(tax_class=cls)), "1000.00", "11000.00")

    def test_explicit_line_rate_wins(self):
        self.assert_money(self.sell(self.product(), tax_rate="0"), "0", "10000")
        self.assert_money(self.sell(self.product(is_taxable=False), tax_rate="7.5"), "750.00", "10750.00")


class IssuedInvoicesKeepTheirRate(DefaultVatBase):
    def edit(self, invoice, product, quantity=1, extra=None):
        items = [{"product_id": product.id, "quantity": quantity, "unit_price": D("10000")}]
        items += extra or []
        return SaleService.update_sale(invoice=invoice, items=items, updated_by=self.user)

    def test_editing_an_issued_zero_vat_invoice_does_not_add_vat(self):
        product = self.product(is_taxable=False)
        inv = self.sell(product)
        Product.objects.filter(pk=product.pk).update(is_taxable=True)  # now taxed at 7.5
        other = self.product()
        inv = self.edit(inv, product, quantity=2, extra=[
            {"product_id": other.id, "quantity": 1, "unit_price": D("10000")}])
        rates = {i.product_id: i.tax_rate for i in inv.items.all()}
        self.assertEqual(rates[product.id], D("0"))        # as billed
        self.assertEqual(rates[other.id], D("7.5"))        # a new line takes today's rule
        self.assert_money(Invoice.objects.get(pk=inv.pk), "750.00", "30750.00")


class SeededClasses(DefaultVatBase):
    def classes(self, org):
        return {c.name: (c.rate, c.treatment)
                for c in TaxClass.all_objects.filter(organisation=org)}

    def run_migration(self):
        seed = import_module("apps.tax.migrations.0010_default_vat_classes").seed
        seed(django_apps, SimpleNamespace(connection=connection))   # only .connection.alias is read

    def test_a_new_business_gets_the_three_classes(self):
        self.assertEqual(self.classes(self.org), {
            "Standard": (D("7.50"), "standard"),
            "Zero-rated": (D("0.00"), "zero_rated"),
            "Exempt": (D("0.00"), "exempt"),
        })

    def test_migration_never_overwrites_and_is_repeatable(self):
        other = OrganisationService.create_organisation(
            name="Second", owner=_user("dv_other@example.com"), extra={"country": "NG"})
        TaxClass.all_objects.filter(organisation__in=[self.org, other]).delete()
        mine = TaxClass.objects.create(organisation=self.org, name="My VAT", rate=D("5"))
        gone = TaxClass.objects.create(organisation=self.org, name="Exempt", rate=D("0"))
        gone.delete()   # soft delete: not brought back
        self.run_migration()
        self.run_migration()
        mine.refresh_from_db()
        self.assertEqual((mine.rate, mine.treatment, mine.is_deleted), (D("5.00"), "standard", False))
        self.assertEqual(set(self.classes(self.org)), {"My VAT", "Exempt", "Zero-rated"})
        self.assertTrue(TaxClass.all_objects.get(pk=gone.pk).is_deleted)
        self.assertEqual(set(self.classes(other)), {"Standard", "Zero-rated", "Exempt"})


class ScreensAndOtherPaths(DefaultVatBase):
    def test_product_api_says_what_a_sale_charges(self):
        plain = self.product()
        exempt = self.product(tax_class=self.vat_class("exempt"))
        res = self.api.get("/api/v1/inventory/products/", {"slim": "1", "page_size": 100})
        rates = {r["id"]: r["vat_rate"] for r in res.data["results"]}
        self.assertEqual(rates[str(plain.id)], "7.5")
        self.assertEqual(rates[str(exempt.id)], "0")

    def test_another_business_cannot_read_the_product_or_its_rate(self):
        plain = self.product()
        user = _user("dv_intruder@example.com")
        org_b = OrganisationService.create_organisation(name="B", owner=user, extra={"country": "NG"})
        api_b = _client(user, org_b)
        self.assertEqual(api_b.get(f"/api/v1/inventory/products/{plain.id}/").status_code, 404)
        ids = {r["id"] for r in api_b.get("/api/v1/tax/classes/").data["results"]}
        self.assertFalse(ids & {str(c.id) for c in TaxClass.objects.filter(organisation=self.org)})

    def order(self, vat_registered, product=None):
        _upgrade_to_business(self.org)
        n = Supplier.objects.filter(organisation=self.org).count()
        supplier = Supplier.objects.create(
            organisation=self.org, name=f"Sup {n}", code=f"SUP{n}", vat_registered=vat_registered)
        product = product or self.product()
        res = self.api.post("/api/v1/purchases/orders/", {
            "supplier": str(supplier.id), "warehouse": str(self.wh.id), "order_date": "2026-01-05",
            "items": [{"product": str(product.id), "quantity_ordered": 1, "unit_cost": "10000"}],
        }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        po = PurchaseOrder.objects.get(pk=res.data["id"])
        return po.tax_amount, po.total_amount

    def test_purchase_order_uses_the_same_rule(self):
        self.assertEqual(self.order("yes"), (D("750.00"), D("10750.00")))
        self.assertEqual(self.order("unknown"), (D("750.00"), D("10750.00")))

    def test_purchase_order_from_a_supplier_not_vat_registered_has_no_vat(self):
        self.assertEqual(self.order("no"), (D("0.00"), D("10000.00")))
        self.assertEqual(self.order("no", self.product(tax_class=self.vat_class("standard"))),
                         (D("0.00"), D("10000.00")))

    def test_purchase_order_when_the_business_does_not_charge_vat_has_none(self):
        self.org.charges_vat = False
        self.org.save(update_fields=["charges_vat"])
        self.assertEqual(self.order("yes"), (D("0.00"), D("10000.00")))

    def test_outside_nigeria_no_class_stays_zero_and_no_classes_are_seeded(self):
        gh = OrganisationService.create_organisation(
            name="Accra", owner=_user("dv_gh@example.com"), extra={"country": "GH"})
        self.assertEqual(TaxClass.all_objects.filter(organisation=gh).count(), 0)
        product = Product.objects.create(
            organisation=gh, sku="GH1", name="Kente", product_type="service", cost_price=0,
            selling_price=D("10000"), unit_of_measure="unit")
        self.assertEqual(SaleService.default_tax_rate(product), D("0"))
