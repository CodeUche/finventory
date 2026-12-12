"""
Tax audit 2026-12-11: the e-invoice VAT category must agree with the VAT return.

The VAT return (apps.tax.vat._bucket) files a 0% line whose product tax class is "exempt" as an
exempt sale. The e-invoice sent to the tax authority used to call the same line "Z" (zero-rated)
whenever the product was still ticked taxable. Zero-rated and exempt are different in law (input
VAT is recoverable on zero-rated supplies only), so the two filings disagreed.
"""
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.einvoicing.services import InvoiceJsonSerializer as S


class TaxCategoryTests(SimpleTestCase):

    def test_exempt_class_at_zero_rate_is_E(self):
        self.assertEqual(S.map_tax_category(True, Decimal("0"), "exempt"), "E")

    def test_zero_rated_class_is_Z(self):
        self.assertEqual(S.map_tax_category(True, Decimal("0"), "zero_rated"), "Z")

    def test_standard_rate_line_is_S_even_if_class_says_exempt(self):
        # VAT was actually charged on the line: the e-invoice must match the tax on it.
        self.assertEqual(S.map_tax_category(True, Decimal("7.5"), "exempt"), "S")

    def test_not_taxable_is_E(self):
        self.assertEqual(S.map_tax_category(False, Decimal("0")), "E")

    def test_no_class_zero_rate_unchanged(self):
        self.assertEqual(S.map_tax_category(True, Decimal("0")), "Z")

    def test_treatment_helper(self):
        self.assertEqual(S._treatment(SimpleNamespace(tax_class=SimpleNamespace(treatment="exempt"))), "exempt")
        self.assertIsNone(S._treatment(SimpleNamespace(tax_class=None)))
        self.assertIsNone(S._treatment(None))
