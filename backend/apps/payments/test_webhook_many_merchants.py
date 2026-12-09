"""
A webhook with no business hint is checked against every merchant that uses the
provider, not just the first 50. The merchant that signed it can be anywhere in
the list.
"""
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role
from apps.payments.test_webhooks_under_rls import Merchant, paystack_body, send
from apps.sales.models import SalePayment


@override_settings(PAYSTACK_SECRET_KEY="sk_platform_test")
class WebhookWithManyMerchants(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        _set_org(SENTINEL)

    def tearDown(self):
        _set_org(SENTINEL)

    def run_with(self, others_first):
        ids = [str(uuid.uuid4()) for _ in range(others_first)] + [str(self.a.org.id)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), as_app_role():
            return send("paystack", paystack_body("REF-alpha-paystack"), self.a.secret)

    def test_the_signing_merchant_is_found_after_more_than_50_others(self):
        res = self.run_with(80)
        self.assertEqual((res.status_code, res.data), (200, {"status": "settled"}))
        _set_org(SENTINEL)
        paid = list(SalePayment.objects.filter(invoice=self.a.invoice))
        self.assertEqual([p.amount for p in paid], [Decimal("2000")])

    def test_a_signature_nobody_owns_is_still_refused_after_many_tries(self):
        ids = [str(uuid.uuid4()) for _ in range(80)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), as_app_role():
            res = send("paystack", paystack_body("REF-alpha-paystack"), "sk_not_anyones_key")
        self.assertEqual(res.status_code, 400)
        _set_org(SENTINEL)
        self.assertEqual(list(SalePayment.objects.filter(invoice=self.a.invoice)), [])


class WebhookSearchIsBounded(WebhookWithManyMerchants):
    def test_search_stops_when_time_is_up_and_asks_for_a_retry(self):
        ids = [str(uuid.uuid4()) for _ in range(5)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), \
                patch("apps.payments.views.WEBHOOK_SEARCH_SECONDS", -1), as_app_role():
            res = send("paystack", paystack_body("REF-alpha-paystack"), "sk_not_anyones_key")
        self.assertEqual(res.status_code, 503)
