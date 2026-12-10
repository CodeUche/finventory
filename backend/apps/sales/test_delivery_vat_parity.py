"""
Delivery-charge VAT: ONE total everywhere (work package C, the parity matrix).

Flag on / off  x  (single rate, mixed rates, discount, whole-invoice adjustment, surcharge, zero-rated, exempt,
VAT-inclusive prices, rounding edges)  x  every surface that shows or carries the total:

  * the server's new sale (the truth)           * the pure rule (apps.sales.delivery_vat) rebuilt from the saved lines
  * Edit Invoice (same lines, same delivery)    * proforma created, then confirmed
  * the figures a receipt / PDF prints          * the e-invoice payload (lines add up to the total, tax matches)
  * the VAT function and the ledger's Output VAT    * the sales turnover lines of the VAT worksheet

each asserted to the kobo against the invoice the server saved. The storefront, quote conversion and recurring
invoices are in the second half. The same cases are written to a JSON file that the web / desktop arithmetic
(frontend/src/lib/saleMath.ts) is tested against, so the two implementations cannot drift:
  backend/apps/sales/fixtures/delivery_vat_vectors.json
The vectors test below fails if that file is not what the server now produces. Regenerate it on purpose with
    UPDATE_DELIVERY_VAT_VECTORS=1 python -m pytest apps/sales/test_delivery_vat_parity.py -k vectors
"""
import json
import os
import random
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from django.test import override_settings
from django.utils import timezone

from apps.accounting.models import JournalLine
from apps.inventory.models import Product
from apps.sales import delivery_vat
from apps.sales.models import Invoice
from apps.sales.services import SaleService
from apps.sales.test_new_sale_and_invoice import URL
from apps.sales.test_vat_follows_ledger import VatBase
from apps.tax.models import TaxClass
from apps.tax.vat import compute_vat

D = Decimal
FIXTURE = Path(__file__).parent / "fixtures" / "delivery_vat_vectors.json"
ON, OFF = True, False
# switch on AND the charge priced like the goods (delivery_charge): what the screens send today
PRICES = "prices"
MODES = (ON, OFF, PRICES)


def mode_name(mode):
    return PRICES if mode == PRICES else ("on" if mode else "off")

# name -> (lines [(unit_price, qty, discount %, rate %, inclusive, taxable)], shipping, adjustment)
SCENARIOS = {
    "single_rate": ([("1000", "2", "0", "7.5", False, True)], "500", "0"),
    "mixed_rates": ([("1000", "1", "0", "7.5", False, True), ("1000", "1", "0", "0", False, False),
                     ("500", "1", "0", "5", False, True)], "400", "0"),
    "discount": ([("1000", "3", "10", "7.5", False, True), ("250.50", "2", "12.5", "7.5", False, True)], "333.33", "0"),
    "adjustment_discount": ([("1000", "1", "0", "7.5", False, True), ("750", "2", "0", "7.5", False, True)], "200", "-150.33"),
    "adjustment_surcharge": ([("1000", "1", "0", "7.5", False, True), ("300", "1", "0", "0", False, False)], "120", "200"),
    "zero_rated": ([("1000", "2", "0", "0", False, True)], "500", "0"),
    "exempt": ([("1000", "2", "0", "0", False, False)], "500", "0"),
    "vat_inclusive": ([("1075", "1", "0", "7.5", True, True), ("1000", "1", "0", "7.5", False, True)], "300", "0"),
    "rounding_edges": ([("333.33", "1", "0", "7.5", False, True), ("333.33", "1", "0", "7.5", False, True),
                        ("333.34", "1", "0", "7.5", False, True)], "100.01", "0"),
    "all_inclusive": ([("1075", "1", "0", "7.5", True, True)], "1500", "0"),
    "one_kobo_delivery": ([("10", "1", "0", "7.5", False, True), ("20", "1", "0", "7.5", False, True),
                           ("30", "1", "0", "7.5", False, True)], "0.01", "0"),
}


class ParityBase(VatBase):
    """Builds invoices from scenario tuples through the real service."""

    def setUp(self):
        super().setUp()
        self._products, self._classes = {}, {}

    def product(self, rate, inclusive, taxable):
        key = (str(rate), inclusive, taxable)
        if key not in self._products:
            tc = None
            if taxable:
                tc = self._classes.get(rate) or TaxClass.objects.create(
                    organisation=self.org, name=f"Parity VAT {rate}", rate=D(rate))
                self._classes[rate] = tc
            self._products[key] = Product.objects.create(
                organisation=self.org, sku=f"P{len(self._products)}", name=f"P{len(self._products)}",
                product_type="service", cost_price=0, selling_price=1000, is_taxable=taxable, tax_class=tc,
                tax_type="inclusive" if inclusive else "exclusive")
        return self._products[key]

    def items(self, lines):
        out = []
        for price, qty, disc, rate, inclusive, taxable in lines:
            p = self.product(rate, inclusive, taxable)
            it = {"product_id": str(p.id), "quantity": D(qty), "unit_price": D(price), "discount_percent": D(disc)}
            if taxable:
                it["tax_rate"] = D(rate)
            out.append(it)
        return out

    def raise_sale(self, lines, shipping, adjustment, flag, **kw):
        charge = {"delivery_charge" if flag == PRICES else "shipping_amount": D(shipping)}
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=bool(flag)):
            return SaleService.create_sale(
                organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
                items=self.items(lines), payment_method=kw.pop("payment_method", "credit"),
                amount_paid=D("0"), adjustment_amount=D(adjustment), **charge, **kw)

    def api_lines(self, lines):
        return [{**i, "quantity": str(i["quantity"]), "unit_price": str(i["unit_price"]),
                 "discount_percent": str(i["discount_percent"]),
                 **({"tax_rate": str(i["tax_rate"])} if "tax_rate" in i else {})} for i in self.items(lines)]


class ParityMatrix(ParityBase):
    def check_identities(self, inv, flag, tag):
        """What a receipt / PDF prints: the rows add up to the total, to the kobo."""
        items = list(inv.items.all())
        goods_tax = sum((i.tax_amount for i in items), D("0"))
        self.assertEqual(inv.tax_amount, goods_tax + inv.shipping_tax_amount, f"{tag}: tax row")
        self.assertEqual(inv.total_amount,
                         sum((i.line_total for i in items), D("0")) + inv.shipping_amount + inv.shipping_tax_amount,
                         f"{tag}: total = lines + delivery + delivery VAT")
        self.assertEqual(sum((i.delivery_tax for i in items), D("0")), inv.shipping_tax_amount, f"{tag}: per-line VAT")
        if flag:
            self.assertEqual(sum((i.delivery_share for i in items), D("0")), inv.shipping_amount, f"{tag}: shares")
        else:
            self.assertEqual(inv.shipping_tax_amount, D("0"), f"{tag}: off means no delivery VAT")
        self.assertEqual(inv.delivery_vat_applied, bool(flag), f"{tag}: stamp")

    def test_every_surface_agrees_with_the_saved_invoice(self):
        for name, (lines, shipping, adjustment) in SCENARIOS.items():
            for flag in MODES:
                tag = f"{name}/{mode_name(flag)}"
                with self.subTest(tag):
                    inv = self.raise_sale(lines, shipping, adjustment, flag)
                    inv.refresh_from_db()
                    self.check_identities(inv, flag, tag)

                    # the pure rule, rebuilt from the saved lines, gives the saved delivery VAT
                    basis = []
                    for i in inv.items.select_related("product").all():
                        inclusive = i.product.tax_type == "inclusive" and i.tax_rate > 0
                        basis.append((i.line_total if inclusive else i.line_total - i.tax_amount, i.tax_rate))
                    rule = delivery_vat.delivery_vat(inv.shipping_amount, basis) if flag else D("0")
                    if flag != PRICES:
                        self.assertEqual(rule, inv.shipping_tax_amount, f"{tag}: pure rule")

                    # Edit Invoice: the same lines and delivery give the same total, and the stamp stays
                    with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=not flag):   # even if the switch flipped since
                        res = self.api.patch(f"{URL}{inv.id}/edit_lines/", {
                            "items": self.api_lines(lines),
                            ("delivery_charge" if flag == PRICES else "shipping_amount"): shipping,
                            "adjustment_amount": adjustment}, format="json")
                    self.assertEqual(res.status_code, 200, f"{tag}: edit {getattr(res, 'data', None)}")
                    again = Invoice.objects.get(id=inv.id)
                    self.assertEqual(
                        (again.total_amount, again.tax_amount, again.shipping_tax_amount),
                        (inv.total_amount, inv.tax_amount, inv.shipping_tax_amount), f"{tag}: edit invoice")
                    self.assertEqual(again.delivery_vat_applied, bool(flag), f"{tag}: edit keeps the stamp")

                    # proforma, then confirmed: one figure
                    pro = self.raise_sale(lines, shipping, adjustment, flag, is_proforma=True)
                    with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=not flag):
                        SaleService.confirm_proforma(pro, actor=self.user, allow_unpaid_walk_in=True)
                    pro.refresh_from_db()
                    self.assertEqual((pro.total_amount, pro.shipping_tax_amount),
                                     (inv.total_amount, inv.shipping_tax_amount), f"{tag}: proforma confirm")

                    # the e-invoice payload: lines add up to the total and the tax matches
                    from apps.einvoicing.services import InvoiceJsonSerializer
                    ids = {str(i.product_id): "X" for i in inv.items.all()}
                    p = InvoiceJsonSerializer.build_invoice_payload(inv, "S", "B", ids)
                    self.assertEqual(D(str(p["tax_inclusive_amount"])), inv.total_amount, f"{tag}: e-invoice total")
                    self.assertEqual(D(str(p["tax_amount"])), inv.tax_amount, f"{tag}: e-invoice tax")
                    lines_net = sum((D(str(i["line_extension_amount"])) for i in p["items"]), D("0")).quantize(D("0.01"))
                    self.assertEqual(lines_net, D(str(p["tax_exclusive_amount"])).quantize(D("0.01")),
                                     f"{tag}: e-invoice lines add up")
                    self.assertEqual(lines_net + inv.tax_amount, inv.total_amount, f"{tag}: e-invoice net + VAT")
                    for line in p["items"]:
                        self.assertEqual(
                            (D(str(line["quantity"])) * D(str(line["unit_price"]))).quantize(D("0.01"), ROUND_HALF_UP)
                            - D(str(line["discount_amount"])), D(str(line["line_extension_amount"])),
                            f"{tag}: e-invoice line arithmetic")
                    delivery_lines = [i for i in p["items"] if i.get("description") == "Delivery charge"]
                    self.assertEqual(sum((D(str(i["tax_amount"])) for i in delivery_lines), D("0")),
                                     inv.shipping_tax_amount, f"{tag}: e-invoice delivery VAT")
                    if inv.shipping_amount > 0:
                        self.assertTrue(delivery_lines, f"{tag}: delivery is a line")

    def test_the_vat_function_the_ledger_and_the_turnover_lines_agree(self):
        today = timezone.localdate()
        for name, (lines, shipping, adjustment) in SCENARIOS.items():
            for flag in MODES:
                tag = f"{name}/{mode_name(flag)}"
                with self.subTest(tag):
                    from apps.accounting.models import JournalEntry
                    JournalEntry.objects.filter(organisation=self.org).delete()
                    Invoice.objects.filter(organisation=self.org).update(status="voided")
                    inv = self.raise_sale(lines, shipping, adjustment, flag)
                    v = compute_vat(self.org, today - timedelta(days=1), today + timedelta(days=1),
                                    with_previous_methods=False)
                    ledger_vat = sum((r.credit - r.debit for r in JournalLine.objects.filter(
                        account=self.acct("vat"), journal_entry__organisation=self.org)), D("0"))
                    self.assertEqual(v["output_vat"], inv.tax_amount, f"{tag}: VAT function")
                    self.assertEqual(ledger_vat, inv.tax_amount, f"{tag}: ledger Output VAT")
                    self.assertEqual(v["invoice_vat_mismatches"], [], f"{tag}: no mismatch")
                    # sales turnover is net of VAT; the delivery charge is part of it for an invoice raised under the
                    # rule (in the bucket of the goods it travelled with), and outside it for an older one
                    expected = inv.total_amount - inv.tax_amount - (D("0") if flag else inv.shipping_amount)
                    self.assertEqual(sum(v["turnover"].values(), D("0")), expected, f"{tag}: turnover")
                    Invoice.objects.filter(id=inv.id).update(status="voided")


class OldInvoicesKeepTheirTreatment(ParityBase):
    LINES = [("1000", "2", "0", "7.5", False, True)]

    def edit(self, inv, **extra):
        return self.api.patch(f"{URL}{inv.id}/edit_lines/", {"items": self.api_lines(self.LINES), **extra}, format="json")

    def test_an_invoice_raised_before_the_rule_is_not_given_delivery_vat_by_an_edit(self):
        inv = self.raise_sale(self.LINES, "500", "0", OFF)
        self.assertEqual((inv.shipping_tax_amount, inv.total_amount), (D("0"), D("2650")))
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=True):
            res = self.edit(inv, shipping_amount="800")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        inv.refresh_from_db()
        self.assertEqual((inv.shipping_tax_amount, inv.total_amount, inv.delivery_vat_applied),
                         (D("0"), D("2950"), False))

    def test_an_invoice_raised_under_the_rule_keeps_it_when_edited_even_if_the_switch_is_off(self):
        inv = self.raise_sale(self.LINES, "500", "0", ON)
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=False):
            res = self.edit(inv, shipping_amount="800")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        inv.refresh_from_db()
        self.assertEqual((inv.shipping_tax_amount, inv.total_amount), (D("60"), D("3010")))

    def test_a_zero_rated_invoice_is_still_under_the_rule(self):
        """shipping_tax_amount alone (0) cannot tell; the stamp does."""
        inv = self.raise_sale([("1000", "1", "0", "0", False, True)], "500", "0", ON)
        self.assertEqual(inv.shipping_tax_amount, D("0"))
        self.assertTrue(inv.delivery_vat_applied)
        self.assertEqual(list(inv.items.values_list("delivery_share", flat=True)), [D("500")])

    def test_the_invoice_api_tells_the_screens_which_treatment_it_has(self):
        inv = self.raise_sale(self.LINES, "500", "0", ON)
        data = self.api.get(f"{URL}{inv.id}/").data
        self.assertTrue(data["delivery_vat_applied"])
        self.assertEqual(D(data["shipping_tax_amount"]), D("37.50"))
        old = self.raise_sale(self.LINES, "500", "0", OFF)
        self.assertFalse(self.api.get(f"{URL}{old.id}/").data["delivery_vat_applied"])

    def test_the_organisation_record_carries_the_switch_for_the_screens(self):
        res = self.api.get(f"/api/v1/tenancy/organisations/{self.org.id}/")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertIs(res.data["delivery_vat_follows_goods"], True)
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=False):
            self.assertIs(self.api.get(f"/api/v1/tenancy/organisations/{self.org.id}/").data["delivery_vat_follows_goods"], False)


class EveryCreatePathUsesTheSameRule(ParityBase):
    """Callers no longer pass a delivery-VAT decision: the rule is read once, in create_sale."""

    def test_create_sale_has_no_caller_side_switch(self):
        import inspect
        self.assertNotIn("charge_delivery_vat", inspect.signature(SaleService.create_sale).parameters)

    def test_the_api_and_a_plain_service_call_give_the_same_total(self):
        lines = [("1000", "2", "0", "7.5", False, True)]
        svc = self.raise_sale(lines, "500", "0", ON)
        res = self.api.post(URL, {
            "customer_id": str(self.customer.id), "warehouse_id": str(self.wh.id), "payment_method": "credit",
            "amount_paid": "0", "shipping_amount": "500", "items": self.api_lines(lines)}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        api = Invoice.objects.get(id=res.data["id"])
        self.assertEqual((api.total_amount, api.shipping_tax_amount), (svc.total_amount, svc.shipping_tax_amount))

    def test_a_quote_converted_to_an_invoice_has_no_delivery_and_the_same_goods_total(self):
        """Quotes carry no delivery charge (there is no field for one), so conversion never adds VAT for one."""
        from apps.quotes.models import Quote, QuoteItem
        q = Quote.objects.create(organisation=self.org, customer=self.customer, warehouse=self.wh,
                                 quote_number="Q-1", issue_date=timezone.localdate(),
                                 valid_until=timezone.localdate() + timedelta(days=7), status="sent", created_by=self.user,
                                 subtotal=D("2000"), tax_amount=D("150"), total_amount=D("2150"))
        p = self.product("7.5", False, True)
        QuoteItem.objects.create(organisation=self.org, quote=q, product=p, quantity=D("2"), unit_price=D("1000"),
                                 discount_percent=D("0"), tax_rate=D("7.5"), line_total=D("2150"))
        from apps.quotes.services import QuoteService
        inv = QuoteService.convert_to_invoice(q, self.user)
        self.assertEqual((inv.shipping_amount, inv.shipping_tax_amount, inv.total_amount),
                         (D("0"), D("0"), D("2150")))

    def test_a_recurring_invoice_has_no_delivery_and_the_goods_total(self):
        lines = [("1000", "2", "0", "7.5", False, True)]
        inv = self.raise_sale(lines, "0", "0", ON, defer_fulfillment=True)
        self.assertEqual((inv.shipping_amount, inv.shipping_tax_amount, inv.total_amount), (D("0"), D("0"), D("2150")))
        # and it is stamped like every other invoice raised today
        self.assertTrue(inv.delivery_vat_applied)


class TheVectorsTheScreensAreTestedAgainst(ParityBase):
    """Cases computed by the server (saved invoices), committed as a fixture, read by
    frontend/src/test/saleMathParity.test.ts. Fails when the committed file is not what the server now produces."""

    @staticmethod
    def random_cases():
        rnd = random.Random(20261205)
        rates = ["0", "5", "7.5", "7.5", "7.5", "10", "15"]
        cases = []
        for n in range(48):
            lines = []
            for _ in range(rnd.randint(1, 4)):
                rate = rnd.choice(rates)
                taxable = rate != "0" or rnd.random() < 0.3          # 0% taxable = zero-rated, else exempt
                inclusive = taxable and rate != "0" and rnd.random() < 0.25
                price = f"{rnd.randint(50, 500000) / 100:.2f}"
                qty = rnd.choice(["1", "2", "3", "0.5", "1.5", "4", "7"])
                disc = rnd.choice(["0", "0", "5", "10", "12.5", "33.33"])
                lines.append((price, qty, disc, rate, inclusive, taxable))
            ship = rnd.choice(["0", "0.01", "99.99", "250", "500", "1234.56", "0.5", "10000"])
            adj = rnd.choice(["0", "0", "0", "-50.50", "-0.01", "123.45", "-1000", "75"])
            cases.append((f"random_{n:02d}", lines, ship, adj))
        return cases

    def build(self):
        out = []
        cases = [(k, *v) for k, v in SCENARIOS.items()] + self.random_cases()
        for name, lines, shipping, adjustment in cases:
            for flag in MODES:
                try:
                    inv = self.raise_sale(lines, shipping, adjustment, flag)
                except ValueError:
                    continue            # a case the server refuses (an adjustment bigger than the basket, ...)
                inv.refresh_from_db()
                rows = list(inv.items.all())
                out.append({
                    "name": f"{name}/{mode_name(flag)}",
                    "deliveryVat": bool(flag), "followsPrices": flag == PRICES,
                    "shipping": shipping, "adjustment": adjustment,
                    "lines": [{"unitPrice": price, "quantity": qty, "discountPercent": disc,
                               "taxRate": rate if taxable else "0", "inclusive": inclusive}
                              for price, qty, disc, rate, inclusive, taxable in lines],
                    "expected": {
                        "subtotal": f"{inv.subtotal:.2f}", "discount": f"{inv.discount_amount:.2f}",
                        "tax": f"{inv.tax_amount - inv.shipping_tax_amount:.2f}",
                        "deliveryTax": f"{inv.shipping_tax_amount:.2f}", "total": f"{inv.total_amount:.2f}",
                        # saved rows have no order of their own: both sides compare them sorted
                        "lines": sorted(({"tax": f"{r.tax_amount:.2f}", "lineTotal": f"{r.line_total:.2f}",
                                          "deliveryShare": f"{r.delivery_share:.2f}",
                                          "deliveryTax": f"{r.delivery_tax:.2f}"} for r in rows),
                                        key=lambda x: (x["tax"], x["lineTotal"], x["deliveryShare"], x["deliveryTax"])),
                    },
                })
                Invoice.objects.filter(id=inv.id).update(status="voided")
        return {"note": "Written by apps/sales/test_delivery_vat_parity.py from saved invoices; do not edit by hand.",
                "vectors": out}

    def test_the_committed_vectors_are_what_the_server_produces(self):
        built = self.build()
        self.assertGreaterEqual(len(built["vectors"]), 60)
        text = json.dumps(built, indent=1, sort_keys=True) + "\n"
        if os.environ.get("UPDATE_DELIVERY_VAT_VECTORS"):
            FIXTURE.parent.mkdir(parents=True, exist_ok=True)
            FIXTURE.write_text(text, encoding="utf-8", newline="\n")
        self.assertTrue(FIXTURE.exists(), "run once with UPDATE_DELIVERY_VAT_VECTORS=1 to write the fixture")
        self.assertEqual(json.loads(FIXTURE.read_text(encoding="utf-8")), json.loads(text),
                         "the server's figures changed: regenerate the vectors AND make saleMath.ts agree")


class OtherSurfacesAgree(ParityBase):
    """The till, the customer statement and the reports."""

    def test_the_till_takes_no_delivery_charge(self):
        """POS / register and the restaurant till have no delivery charge to add (a delivery order type exists,
        but no fee): their invoices are goods only, whatever the switch says."""
        import inspect
        from apps.pos.services import POSOrderService
        params = inspect.signature(POSOrderService.create_order).parameters
        self.assertFalse([p for p in params if "ship" in p or "deliver" in p])

    def test_the_customer_statement_lists_the_delivery_so_its_lines_tie_to_the_invoice_total(self):
        inv = self.raise_sale([("1000", "2", "0", "7.5", False, True)], "500", "0", ON)
        res = self.api.get(f"/api/v1/customers/{self.customer.id}/statement/")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        row = next(i for i in res.data["invoices"] if i["invoice_number"] == inv.invoice_number)
        self.assertEqual((D(row["shipping_amount"]), D(row["shipping_tax_amount"])), (D("500"), D("37.50")))
        lines = sum((D(i["line_total"]) for i in row["items"]), D("0"))
        self.assertEqual(lines + D(row["shipping_amount"]) + D(row["shipping_tax_amount"]), D(row["total_amount"]))

    def test_customer_net_sales_follow_the_ledger_through_a_delivery_refund(self):
        """Net sales by customer tie to the Profit & Loss: the delivery income is in it, and a return that
        refunds the delivery takes it back out."""
        from apps.reports.services import ReportService
        inv = self.raise_sale([("1000", "1", "0", "7.5", False, True)], "100", "0", ON)
        self.assertEqual(ReportService._net_sales_by_customer(self.org, None, None)[self.customer.id], D("1100"))
        item = inv.items.get()
        res = self.api.post(f"{URL}{inv.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}], "refund_delivery": True}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        self.assertEqual(ReportService._net_sales_by_customer(self.org, None, None)[self.customer.id], D("0"))
