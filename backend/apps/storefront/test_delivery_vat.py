"""
Storefront checkout and delivery-charge VAT: the total the customer is quoted, the order total, the order tracking
page, the invoice raised from the order and the amount the payment gateway is asked to charge are ONE figure, to
the kobo, for every kind of cart, with the delivery-VAT switch on or off.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings

from apps.payments.models import PaymentGatewayConfig
from apps.payments.providers.base import CheckoutSession
from apps.payments.services import PaymentService
from apps.storefront.models import StorefrontOrder
from apps.storefront.tests import StorefrontTestBase
from apps.tax.models import TaxClass

D = Decimal


class CheckoutHelpers(StorefrontTestBase):
    def setUp(self):
        super().setUp()
        self.vat = TaxClass.objects.create(organisation=self.org, name="VAT", rate=D("7.5"))
        self.zero = TaxClass.objects.create(organisation=self.org, name="Zero", rate=D("0"))
        self.shop.fixed_delivery_charge = D("1500")
        self.shop.save(update_fields=["fixed_delivery_charge"])
        self.config = PaymentGatewayConfig.objects.create(
            organisation=self.org, provider="paystack", public_key="pk_test", secret_key="sk_test",
            webhook_secret="whsec", is_active=True)

    def taxable(self, sku, price, cls=None, tax_type="exclusive"):
        p = self._product(sku, sku, cost="100", price=price, stock=50)
        p.is_taxable = cls is not None
        p.tax_class = cls
        p.tax_type = tax_type
        p.save()
        return p

    def cart(self, *pairs):
        return [{"product": str(p.id), "quantity": str(q)} for p, q in pairs]

    def quote(self, items, fulfilment="delivery"):
        return self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/",
                                {"fulfilment": fulfilment, "items": items}, format="json")

    def order(self, items, fulfilment="delivery"):
        res = self.public.post(f"/api/v1/shop/{self.shop.slug}/orders/", {
            "customer_name": "Ada Buyer", "customer_phone": "08030000000", "fulfilment": fulfilment,
            "delivery_address": "12 Allen Ave", "items": items}, format="json")
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        return res

    def assert_one_total(self, items, flag, tag, expect_delivery_vat=None):
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=flag):
            before = StorefrontOrder.objects.count()
            q = self.quote(items)
            self.assertEqual(q.status_code, 200, f"{tag}: {getattr(q, 'data', None)}")
            self.assertEqual(StorefrontOrder.objects.count(), before, f"{tag}: a quote saves nothing")
            placed = self.order(items)
            order = StorefrontOrder.objects.get(reference=placed.data["reference"])
            self.client.post(f"/api/v1/storefront/orders/{order.id}/accept/")
            order.refresh_from_db()
            inv = order.invoice
            # quote == order == tracking page == invoice, to the kobo
            self.assertEqual(D(q.data["total"]), order.total, f"{tag}: quote vs order")
            self.assertEqual(D(q.data["delivery_vat"]), order.delivery_vat, f"{tag}: quote delivery VAT")
            self.assertEqual(D(placed.data["total"]), order.total)
            tracked = self.public.get(f"/api/v1/shop/{self.shop.slug}/orders/{order.reference}/").data
            self.assertEqual((D(tracked["total"]), D(tracked["delivery_fee"]), D(tracked["delivery_vat"])),
                             (order.total, order.delivery_fee, order.delivery_vat), f"{tag}: tracking page")
            self.assertEqual(inv.total_amount, order.total, f"{tag}: invoice total")
            self.assertEqual(inv.shipping_amount, order.delivery_fee, f"{tag}: invoice delivery")
            self.assertEqual(inv.shipping_tax_amount, order.delivery_vat, f"{tag}: invoice delivery VAT")
            self.assertEqual(order.total, order.subtotal + order.delivery_fee + order.delivery_vat)
            if expect_delivery_vat is not None:
                self.assertEqual(order.delivery_vat, D(expect_delivery_vat), f"{tag}: expected delivery VAT")
            # the amount the gateway is asked to charge is the invoice total
            seen = {}

            def fake(self_, **kw):
                seen["amount"] = kw["amount"]
                return CheckoutSession(reference=f"AUD-{kw['reference']}", url="https://checkout.paystack.com/x",
                                       provider_reference="p1", raw={})
            with patch("apps.payments.providers.paystack.PaystackProvider.initialize_checkout", new=fake):
                PaymentService.create_payment_link(inv)
            self.assertEqual(D(str(seen["amount"])), order.total, f"{tag}: gateway amount")
            return order


class StorefrontDeliveryVat(CheckoutHelpers):
    def test_every_cart_has_one_total_with_the_switch_on_and_off(self):
        taxed = self.taxable("TX", "1000", self.vat)
        zero = self.taxable("ZR", "1000", self.zero)
        exempt = self.taxable("EX", "1000", None)
        inclusive = self.taxable("IN", "1075", self.vat, tax_type="inclusive")
        carts = {
            "single_rate": (self.cart((taxed, 2)), "112.50"),
            "zero_rated": (self.cart((zero, 2)), "0.00"),
            "exempt": (self.cart((exempt, 2)), "0.00"),
            "mixed": (self.cart((taxed, 1), (exempt, 1)), None),
            "inclusive": (self.cart((inclusive, 1)), "104.65"),     # inside the 1,500, not on top
            "inclusive_and_exclusive": (self.cart((inclusive, 1), (taxed, 3), (zero, 1)), None),
        }
        for name, (items, delivery_vat) in carts.items():
            for flag in (True, False):
                with self.subTest(f"{name}/{'on' if flag else 'off'}"):
                    expected = delivery_vat if flag else "0.00"      # None: not pinned, only the parity is checked
                    self.assert_one_total(items, flag, f"{name}/{flag}", expect_delivery_vat=expected)

    def test_a_mixed_cart_splits_the_delivery_by_line_value(self):
        taxed = self.taxable("TX", "1000", self.vat)
        exempt = self.taxable("EX", "1000", None)
        # 1,000 taxed + 1,000 exempt, delivery 1,500: half is taxable, 1,500 x 50% x 7.5% = 56.25
        o = self.assert_one_total(self.cart((taxed, 1), (exempt, 1)), True, "mixed",
                                  expect_delivery_vat="56.25")
        self.assertEqual(o.delivery_fee, D("1500.00"))

    def test_pickup_and_free_delivery_carry_no_delivery_vat(self):
        taxed = self.taxable("TX", "1000", self.vat)
        q = self.quote(self.cart((taxed, 1)), fulfilment="pickup")
        self.assertEqual((D(q.data["delivery_fee"]), D(q.data["delivery_vat"])), (D("0"), D("0")))
        self.shop.free_delivery_threshold = D("1000")
        self.shop.save(update_fields=["free_delivery_threshold"])
        q = self.quote(self.cart((taxed, 1)))
        self.assertEqual((D(q.data["delivery_fee"]), D(q.data["delivery_vat"])), (D("0"), D("0")))

    def test_an_order_placed_before_the_fee_was_stored_separately_still_invoices_its_delivery(self):
        """Old rows: delivery_fee and delivery_vat are 0 and total - subtotal is the whole fee, as before."""
        with override_settings(SALES_DELIVERY_VAT_FOLLOWS_GOODS=False):
            res = self.order(self.cart((self.rice, 1)))
        order = StorefrontOrder.objects.get(reference=res.data["reference"])
        StorefrontOrder.objects.filter(id=order.id).update(delivery_fee=D("0"), delivery_vat=D("0"))
        self.client.post(f"/api/v1/storefront/orders/{order.id}/accept/")
        order.refresh_from_db()
        self.assertEqual(order.invoice.shipping_amount, D("1500"))

    def test_the_quote_is_public_but_refuses_an_unavailable_item_and_a_shop_that_is_closed(self):
        res = self.quote([{"product": "00000000-0000-0000-0000-000000000000", "quantity": "1"}])
        self.assertEqual(res.status_code, 422)
        self.shop.is_published = False
        self.shop.save(update_fields=["is_published"])
        self.assertEqual(self.quote(self.cart((self.rice, 1))).status_code, 404)

    def test_a_quote_cannot_be_read_through_another_shop(self):
        """The quote prices from the shop in the URL only: another shop's product is 'no longer available'."""
        from apps.inventory.models import Product
        from apps.storefront.models import Storefront
        from apps.authentication.models import User
        from apps.tenancy.services import OrganisationService
        other_user = User.objects.create_user(email="other-q@example.com", password="TestPass123!",
                                              first_name="O", last_name="Q", is_verified=True)
        other_org = OrganisationService.create_organisation(
            name="Other Q", owner=other_user, extra={"currency": "NGN", "country": "NG"})
        Storefront.objects.create(organisation=other_org, slug="other-q", is_published=True)
        foreign = Product.objects.create(organisation=other_org, sku="F1", name="Foreign", cost_price=1,
                                         selling_price=100, is_published=True)
        res = self.quote([{"product": str(foreign.id), "quantity": "1"}])
        self.assertEqual(res.status_code, 422)


class DeliveryFeeFollowsThePriceBasis(CheckoutHelpers):
    """Founder, 2026-12-07: the delivery fee is priced like the goods. Prices include VAT: the 1,500 fee
    includes it and the customer pays 1,500. Prices exclude VAT: VAT is added on top."""

    def test_with_vat_inclusive_prices_the_customer_pays_the_fee_as_shown(self):
        inclusive = self.taxable("IN", "1075", self.vat, tax_type="inclusive")
        q = self.quote(self.cart((inclusive, 1))).data
        self.assertEqual(
            (D(q["total"]), D(q["delivery_fee"]), D(q["delivery_vat"]), D(q["delivery_vat_included"])),
            (D("2575"), D("1395.35"), D("104.65"), D("104.65")))
        order = self.assert_one_total(self.cart((inclusive, 1)), True, "inclusive")
        self.assertEqual((order.total, order.delivery_charge), (D("2575"), D("1500")))
        tracked = self.public.get(f"/api/v1/shop/{self.shop.slug}/orders/{order.reference}/").data
        self.assertEqual(D(tracked["delivery_vat_included"]), D("104.65"))
        inv = order.invoice
        self.assertEqual((inv.total_amount, inv.shipping_amount, inv.shipping_tax_amount, inv.delivery_charge),
                         (D("2575"), D("1395.35"), D("104.65"), D("1500")))

    def test_with_vat_exclusive_prices_vat_is_added_on_top(self):
        taxed = self.taxable("TX", "1000", self.vat)
        q = self.quote(self.cart((taxed, 1))).data
        self.assertEqual((D(q["total"]), D(q["delivery_vat"]), D(q["delivery_vat_included"])),
                         (D("2687.50"), D("112.50"), D("0")))

    def test_an_order_placed_before_the_change_is_invoiced_at_the_total_it_showed(self):
        inclusive = self.taxable("IN", "1075", self.vat, tax_type="inclusive")
        res = self.order(self.cart((inclusive, 1)))
        order = StorefrontOrder.objects.get(reference=res.data["reference"])
        # as 0.4.3 saved it: 1,500 net, 112.50 on top, no delivery_charge
        StorefrontOrder.objects.filter(id=order.id).update(
            delivery_charge=None, delivery_fee=D("1500"), delivery_vat=D("112.50"), total=D("2687.50"))
        self.client.post(f"/api/v1/storefront/orders/{order.id}/accept/")
        order.refresh_from_db()
        self.assertEqual((order.invoice.total_amount, order.invoice.shipping_amount), (D("2687.50"), D("1500")))
