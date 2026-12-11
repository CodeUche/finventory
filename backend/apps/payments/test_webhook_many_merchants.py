"""
A webhook with no business hint is checked against every merchant that uses the
provider, not just the first 50. The merchant that signed it can be anywhere in
the list.
"""
import hashlib
import hmac
import json
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role
from apps.payments.models import PaymentGatewayConfig
from apps.payments.providers import get_provider
from apps.payments.serializers import PaymentGatewayConfigSerializer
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


@override_settings(PAYSTACK_SECRET_KEY="sk_platform_test")
class MerchantWebhookAddress(WebhookWithManyMerchants):
    """/webhook/paystack/<business id>/ checks that business only, with its own secret."""

    def send_to(self, org_id, secret):
        raw = json.dumps(paystack_body("REF-alpha-paystack")).encode()
        sig = hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest()
        ids = [str(uuid.uuid4()) for _ in range(80)] + [str(self.a.org.id)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), \
                patch("apps.payments.views.get_provider", wraps=get_provider) as tried, as_app_role():
            res = APIClient().post(f"/api/v1/payments/webhook/paystack/{org_id}/", raw,
                                   content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig)
        return res, tried.call_count

    def test_only_the_named_business_is_tried(self):
        res, tried = self.send_to(self.a.org.id, self.a.secret)
        self.assertEqual((res.status_code, res.data, tried), (200, {"status": "settled"}, 1))

    def test_the_signature_must_still_match_that_business(self):
        res, _ = self.send_to(self.a.org.id, "sk_someone_else")
        self.assertEqual(res.status_code, 400)
        res, tried = self.send_to(uuid.uuid4(), self.a.secret)
        self.assertEqual((res.status_code, tried), (400, 0))
        _set_org(SENTINEL)
        self.assertEqual(list(SalePayment.objects.filter(invoice=self.a.invoice)), [])

    def test_the_settings_screen_is_given_the_address(self):
        config = PaymentGatewayConfig.objects.filter(organisation=self.a.org, provider="paystack")
        _set_org(str(self.a.org.id))
        url = PaymentGatewayConfigSerializer(config.get()).data["webhook_url"]
        self.assertEqual(url, f"/api/v1/payments/webhook/paystack/{self.a.org.id}/")
