"""
Security findings F1 and F8 on the public shop.

F1: the price check (quote) must be a pure calculation that writes nothing, has its own
    tighter rate limit, and the limit cannot be dodged by sending a made-up X-Forwarded-For.
F8: odd quantities (NaN, Infinity, tiny, huge, too many decimals) get a clean 400, never a 500.
"""
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.storefront.models import StorefrontOrder
from apps.storefront.tests import StorefrontTestBase

D = Decimal
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "sec043"}}


class QuoteWritesNothing(StorefrontTestBase):
    def quote(self, items, **extra):
        return self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/",
                                {"fulfilment": "pickup", "items": items}, format="json", **extra)

    def test_a_quote_runs_no_insert_update_or_delete(self):
        items = [{"product": str(self.rice.id), "quantity": "2"}]
        with CaptureQueriesContext(connection) as ctx:
            res = self.quote(items)
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        writes = [q["sql"][:60] for q in ctx.captured_queries
                  if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "SAVEPOINT"))]
        self.assertEqual(writes, [], "a quote must not write to the database at all")
        self.assertEqual(StorefrontOrder.objects.count(), 0)

    def test_quote_gives_the_same_figures_as_the_order(self):
        items = [{"product": str(self.rice.id), "quantity": "2"}]
        q = self.quote(items)
        o = self.public.post(f"/api/v1/shop/{self.shop.slug}/orders/", self._order_payload(), format="json")
        self.assertEqual(o.status_code, 201)
        self.assertEqual(D(q.data["total"]), D(str(o.data["total"])))
        self.assertEqual(D(q.data["subtotal"]), D(str(o.data["subtotal"])))

    def test_a_quote_still_refuses_a_closed_shop_and_a_minimum_order(self):
        self.shop.minimum_order = D("100000")
        self.shop.save()
        res = self.quote([{"product": str(self.rice.id), "quantity": "1"}])
        self.assertEqual(res.status_code, 422)
        self.shop.minimum_order = D("0")
        self.shop.accepts_orders = False
        self.shop.save()
        res = self.quote([{"product": str(self.rice.id), "quantity": "1"}])
        self.assertEqual(res.status_code, 422)


@override_settings(CACHES=LOCMEM)
class QuoteThrottle(StorefrontTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def tearDown(self):
        cache.clear()

    def quote(self, **extra):
        return self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/",
                                {"fulfilment": "pickup", "items": [{"product": str(self.rice.id), "quantity": "1"}]},
                                format="json", **extra)

    def test_quotes_have_their_own_limit_of_20_a_minute(self):
        codes = [self.quote().status_code for _ in range(21)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20], 429)

    def test_browsing_is_not_slowed_by_quotes(self):
        for _ in range(21):
            self.quote()
        self.assertEqual(self.public.get(f"/api/v1/shop/{self.shop.slug}/").status_code, 200)

    def test_a_made_up_forwarded_for_header_does_not_dodge_the_limit(self):
        # The load balancer appends the real address LAST; anything the caller puts in front is theirs.
        codes = [self.quote(HTTP_X_FORWARDED_FOR=f"10.0.0.{i}, 203.0.113.9").status_code for i in range(21)]
        self.assertEqual(codes[-1], 429)

    def test_the_proxy_count_is_a_setting_defaulting_to_one(self):
        self.assertEqual(settings.REST_FRAMEWORK["NUM_PROXIES"], 1)

    def test_the_order_limit_still_works(self):
        codes = []
        for _ in range(11):
            codes.append(self.public.post(f"/api/v1/shop/{self.shop.slug}/orders/",
                                          self._order_payload(), format="json").status_code)
        self.assertEqual(codes[-1], 429)


class OddQuantities(StorefrontTestBase):
    BAD = ["NaN", "sNaN", "Infinity", "-Infinity", "1e-5", "0.0001", "1.2345", "1e400", "1e-999999", "10001", "abc", ""]

    def post_both(self, quantity):
        item = [{"product": str(self.rice.id), "quantity": quantity}]
        q = self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/", {"fulfilment": "pickup", "items": item},
                             format="json")
        o = self.public.post(f"/api/v1/shop/{self.shop.slug}/orders/",
                             self._order_payload(items=item), format="json")
        return q.status_code, o.status_code

    def test_every_odd_quantity_is_a_400_never_a_500(self):
        for bad in self.BAD:
            self.assertEqual(self.post_both(bad), (400, 400), f"quantity {bad!r}")

    def test_a_sensible_fraction_still_works(self):
        self.assertEqual(self.post_both("0.5"), (200, 201))
        self.assertEqual(self.post_both("0.001"), (200, 201))

    def test_a_non_numeric_non_uuid_product_is_a_400(self):
        res = self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/",
                               {"fulfilment": "pickup", "items": [{"product": "not-a-uuid", "quantity": "1"}]},
                               format="json")
        self.assertEqual(res.status_code, 400)

    def test_a_line_that_rounds_to_nothing_while_the_price_is_not_zero_is_refused(self):
        cheap = self._product("PENNY", "Penny item", cost="0.01", price="0.01", stock=5)
        item = [{"product": str(cheap.id), "quantity": "0.001"}]
        q = self.public.post(f"/api/v1/shop/{self.shop.slug}/quote/", {"fulfilment": "pickup", "items": item},
                             format="json")
        o = self.public.post(f"/api/v1/shop/{self.shop.slug}/orders/", self._order_payload(items=item), format="json")
        self.assertEqual((q.status_code, o.status_code), (400, 400))
        self.assertEqual(StorefrontOrder.objects.count(), 0)
