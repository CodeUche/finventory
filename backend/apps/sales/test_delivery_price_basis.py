"""
In-app delivery charge, VAT-inclusive prices (founder, 2026-12-07): `delivery_charge` is the charge as quoted and is
priced like the goods it travels with. Inclusive lines: the VAT is inside the charge. Exclusive lines: on top.
`shipping_amount` stays what it always was (ex-VAT), and a caller that still sends it keeps the old treatment.
"""
from decimal import Decimal

from apps.sales.models import Invoice
from apps.sales.test_delivery_vat_parity import ParityBase
from apps.sales.test_new_sale_and_invoice import URL

D = Decimal
INCLUSIVE = [("1075", "1", "0", "7.5", True, True)]
EXCLUSIVE = [("1000", "1", "0", "7.5", False, True)]


class DeliveryChargeFollowsThePriceBasis(ParityBase):
    def create(self, lines, **extra):
        res = self.api.post(URL, {
            "customer_id": str(self.customer.id), "warehouse_id": str(self.wh.id), "payment_method": "credit",
            "amount_paid": "0", "items": self.api_lines(lines), **extra}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        return Invoice.objects.get(id=res.data["id"])

    def money(self, inv):
        inv.refresh_from_db()
        return (inv.total_amount, inv.shipping_amount, inv.shipping_tax_amount, inv.delivery_vat_included)

    def edit(self, inv, lines, **extra):
        res = self.api.patch(f"{URL}{inv.id}/edit_lines/", {"items": self.api_lines(lines), **extra}, format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))

    def test_inclusive_goods_the_charge_includes_its_vat(self):
        inv = self.create(INCLUSIVE, delivery_charge="1500", shipping_amount="1500")
        self.assertEqual(self.money(inv), (D("2575"), D("1395.35"), D("104.65"), D("104.65")))
        self.assertEqual(list(inv.items.values_list("delivery_share", "delivery_tax")), [(D("1395.35"), D("104.65"))])
        data = self.api.get(f"{URL}{inv.id}/").data
        self.assertEqual((D(data["delivery_charge"]), D(data["delivery_vat_included"]), data["delivery_follows_prices"]),
                         (D("1500"), D("104.65"), True))

    def test_exclusive_goods_vat_is_added_on_top(self):
        inv = self.create(EXCLUSIVE, delivery_charge="1500")
        self.assertEqual(self.money(inv), (D("2687.50"), D("1500"), D("112.50"), D("0")))

    def test_a_mixed_basket_each_share_follows_its_own_line(self):
        inv = self.create([("1000", "1", "0", "7.5", True, True), ("1000", "1", "0", "7.5", False, True)],
                          delivery_charge="1000")
        # 500 inclusive (34.88 inside) + 500 exclusive (37.50 on top)
        self.assertEqual(self.money(inv), (D("3112.50"), D("965.12"), D("72.38"), D("34.88")))

    def test_editing_does_not_take_the_vat_out_twice(self):
        inv = self.create(INCLUSIVE, delivery_charge="1500")
        self.edit(inv, INCLUSIVE, delivery_charge="1500")
        self.assertEqual(self.money(inv)[0], D("2575"))
        # an app that has not updated yet sends back the stored ex-VAT figure: nothing moves
        self.edit(inv, INCLUSIVE, shipping_amount="1395.35")
        self.assertEqual(self.money(inv)[0], D("2575"))
        self.edit(inv, INCLUSIVE)
        self.assertEqual(self.money(inv)[0], D("2575"))

    def test_an_invoice_raised_the_old_way_keeps_vat_on_top(self):
        inv = self.create(INCLUSIVE, shipping_amount="1500")
        self.assertEqual(self.money(inv), (D("2687.50"), D("1500"), D("112.50"), D("0")))
        self.assertFalse(self.api.get(f"{URL}{inv.id}/").data["delivery_follows_prices"])
        self.edit(inv, INCLUSIVE, shipping_amount="1500")
        self.assertEqual(self.money(inv)[0], D("2687.50"))

    def test_the_switch_off_means_no_vat_either_way(self):
        from django.test import override_settings
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=False):
            inv = self.create(INCLUSIVE, delivery_charge="1500")
        self.assertEqual(self.money(inv), (D("2575"), D("1500"), D("0"), D("0")))

    def test_a_negative_charge_is_refused(self):
        res = self.api.post(URL, {"customer_id": str(self.customer.id), "warehouse_id": str(self.wh.id),
                                  "payment_method": "credit", "delivery_charge": "-5",
                                  "items": self.api_lines(INCLUSIVE)}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_a_return_with_the_delivery_hands_back_the_charge_and_the_ledger_and_einvoice_agree(self):
        from apps.einvoicing.services import InvoiceJsonSerializer
        inv = self.create(INCLUSIVE, delivery_charge="1500")
        p = InvoiceJsonSerializer.build_invoice_payload(inv, "S", "B", {str(i.product_id): "X" for i in inv.items.all()})
        self.assertEqual((D(str(p["tax_inclusive_amount"])), D(str(p["tax_amount"]))), (D("2575"), D("179.65")))
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(inv.items.get().id), "quantity_returned": "1"}],
            "refund_delivery": True}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        from apps.sales.models import SaleReturn
        ret = SaleReturn.objects.get(invoice=inv)
        self.assertEqual((ret.delivery_refund_amount, ret.delivery_tax_refund, ret.total_refund),
                         (D("1395.35"), D("104.65"), D("2575")))


class OldRowsAreLeftAlone(ParityBase):
    """The new columns are EMPTY unless a charge is given. MoneyField defaults to 0, which would have filled every
    invoice and order already in the database and read them as a negative VAT inside the delivery."""

    def test_the_new_columns_default_to_empty(self):
        from apps.storefront.models import StorefrontOrder
        self.assertIsNone(Invoice().delivery_charge)
        self.assertIsNone(StorefrontOrder().delivery_charge)
        self.assertIsNone(Invoice._meta.get_field("delivery_charge").get_default())

    def test_the_migrations_do_not_backfill_existing_rows(self):
        from importlib import import_module
        for name in ("apps.sales.migrations.0031_invoice_delivery_charge",
                     "apps.storefront.migrations.0005_storefrontorder_delivery_charge"):
            field = import_module(name).Migration.operations[0].field
            self.assertTrue(field.null, name)
            self.assertIsNone(field.get_default(), name)
