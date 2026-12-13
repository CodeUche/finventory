"""The "discount or extra charge on goods" must show up, and add up, wherever the invoice is sent."""
from apps.einvoicing.services import InvoiceJsonSerializer
from apps.sales.test_delivery_vat_parity import D, ParityBase

EXCLUSIVE = [(1000, 1, 0, "7.5", False, True)]
INCLUSIVE = [(1075, 1, 0, "7.5", True, True)]


def payload(inv):
    return InvoiceJsonSerializer.build_invoice_payload(
        inv, "S", "B", {str(i.product_id): "X" for i in inv.items.all()})


class AdjustmentOnDocuments(ParityBase):
    def assert_payload(self, inv, net, vat, total, price, discount):
        p = payload(inv)
        line = p["items"][0]
        self.assertEqual(
            (D(str(p["tax_exclusive_amount"])), D(str(p["tax_amount"])), D(str(p["tax_inclusive_amount"]))),
            (D(net), D(vat), D(total)))
        self.assertEqual(D(str(line["line_extension_amount"])), D(net))
        self.assertEqual((D(str(line["unit_price"])), D(str(line["discount_amount"]))), (D(price), D(discount)))
        self.assertEqual(D(str(p["discount_amount"])), D(discount))

    def test_extra_charge_on_an_exclusive_price(self):
        inv = self.raise_sale(EXCLUSIVE, 0, "100", 0)
        self.assertEqual((inv.tax_amount, inv.total_amount), (D("82.50"), D("1182.50")))
        self.assert_payload(inv, "1100", "82.50", "1182.50", "1100", "0")

    def test_discount_on_an_inclusive_price(self):
        inv = self.raise_sale(INCLUSIVE, 0, "-75", 0)
        self.assertEqual((inv.tax_amount, inv.total_amount), (D("69.77"), D("1000")))
        self.assert_payload(inv, "930.23", "69.77", "1000", "1000", "69.77")

    def test_emailed_invoice_rows_add_up(self):
        from apps.sales.views import _email_summary_rows
        for lines, amount, expected in (
            (EXCLUSIVE, "100", [("Subtotal", D("1000")), ("Extra charge", D("100")),
                                ("VAT", D("82.50")), ("Total", D("1182.50"))]),
            (INCLUSIVE, "-75", [("Subtotal", D("1075")), ("Discount", D("-75")),
                                ("Total", D("1000")), ("VAT included in prices", D("69.77"))]),
        ):
            with self.subTest(amount):
                self.assertEqual(_email_summary_rows(self.raise_sale(lines, 0, amount, 0)), expected)

    def test_a_discount_larger_than_the_line_is_refused(self):
        for lines, amount in ((INCLUSIVE, "-1075.01"), (EXCLUSIVE, "-1000.01"),
                              (EXCLUSIVE + INCLUSIVE, "-2075.01")):
            with self.subTest(amount), self.assertRaises(ValueError):
                self.raise_sale(lines, 0, amount, 0)
