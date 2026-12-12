"""Security round 047: shared gateway secrets, merchant events cannot activate plans, public webhook address."""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role
from apps.payments.models import PaymentGatewayConfig
from apps.payments.serializers import PaymentGatewayConfigSerializer
from apps.payments.test_webhooks_under_rls import Merchant, paystack_body, send
from apps.sales.models import SalePayment


@override_settings(PAYSTACK_SECRET_KEY="sk_platform_test")
class SharedSecretWebhook(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        self.b = Merchant("bravo")
        _set_org(SENTINEL)

    def tearDown(self):
        _set_org(SENTINEL)

    def test_two_merchants_with_one_secret_gives_a_retryable_503_and_settles_nothing(self):
        PaymentGatewayConfig.objects.filter(organisation=self.b.org).update(secret_key=self.a.secret)
        ids = [str(self.a.org.id), str(self.b.org.id)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), as_app_role():
            res = send("paystack", paystack_body("REF-alpha-paystack"), self.a.secret)
        self.assertEqual(res.status_code, 503)
        _set_org(SENTINEL)
        self.assertFalse(SalePayment.objects.filter(invoice=self.a.invoice).exists())
        self.assertFalse(SalePayment.objects.filter(invoice=self.b.invoice).exists())

    def test_one_matching_merchant_still_settles(self):
        ids = [str(self.b.org.id), str(self.a.org.id)]
        with patch("apps.payments.views.tenant_ids_for", return_value=ids), as_app_role():
            res = send("paystack", paystack_body("REF-alpha-paystack"), self.a.secret)
        self.assertEqual((res.status_code, res.data), (200, {"status": "settled"}))

    def test_a_merchant_signed_event_with_plan_id_never_activates_a_plan(self):
        body = paystack_body("REF-alpha-paystack")
        body["data"]["metadata"] = {"plan_id": "whatever"}
        with patch("apps.subscriptions.services.PaystackSubscriptionService.activate_from_webhook") as act, \
                patch("apps.payments.views.tenant_ids_for", return_value=[str(self.a.org.id)]), as_app_role():
            res = send("paystack", body, self.a.secret)
        act.assert_not_called()
        self.assertNotEqual(res.data.get("status"), "subscription")


class GatewaySecretUniqueness(TestCase):
    def setUp(self):
        self.a = Merchant("alpha")
        self.b = Merchant("bravo")
        PaymentGatewayConfig.objects.filter(organisation=self.b.org).delete()
        self.api = APIClient()
        self.api.force_authenticate(self.b.user)

    def _post(self, **extra):
        return self.api.post("/api/v1/payments/gateways/", {"provider": "paystack", "secret_key": self.a.secret, **extra},
                             format="json", HTTP_X_ORGANISATION_ID=str(self.b.org.id))

    def test_a_secret_used_by_another_business_is_refused_in_plain_words(self):
        res = self._post()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("already in use by another business", str(res.data))
        self.assertFalse(PaymentGatewayConfig.objects.filter(organisation=self.b.org).exists())

    def test_webhook_secret_is_checked_too(self):
        res = self._post(secret_key="sk_mine_unique", webhook_secret=self.a.secret)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("webhook_secret", str(res.data))

    def test_a_fresh_secret_is_accepted(self):
        res = self._post(secret_key="sk_mine_unique")
        self.assertIn(res.status_code, (200, 201), res.data)


class WebhookAddress(TestCase):
    def setUp(self):
        self.a = Merchant("alpha")
        self.cfg = PaymentGatewayConfig.objects.get(organisation=self.a.org, provider="paystack")

    @override_settings(BACKEND_URL="https://api.audity.africa/")
    def test_uses_the_configured_public_address(self):
        url = PaymentGatewayConfigSerializer(self.cfg).data["webhook_url"]
        self.assertEqual(url, f"https://api.audity.africa/api/v1/payments/webhook/paystack/{self.a.org.id}/")

    @override_settings(BACKEND_URL="http://localhost:8000", ALLOWED_HOSTS=["seen.example.com"])
    def test_without_a_configured_address_it_falls_back_to_the_request(self):
        from rest_framework.test import APIRequestFactory
        from rest_framework.request import Request
        req = Request(APIRequestFactory().get("/", HTTP_HOST="seen.example.com"))
        url = PaymentGatewayConfigSerializer(self.cfg, context={"request": req}).data["webhook_url"]
        self.assertTrue(url.startswith("http://seen.example.com/api/v1/payments/webhook/paystack/"))
