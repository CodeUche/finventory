"""
No paid plan, and no longer interval, without a verified payment or an
explicit staff grant.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.connectors.models import ConnectorAddonSubscription
from apps.subscriptions.models import PaymentHistory, Plan
from apps.subscriptions.payment_engine import PaymentEngine
from apps.subscriptions.services import SubscriptionService
from apps.subscriptions.test_pending_resolution import EMAIL, GET, POST, _init_ok, _org, _verify

UPGRADE = "/api/v1/subscriptions/upgrade/"
TRIAL = "/api/v1/subscriptions/start-trial/"
FREE = "/api/v1/subscriptions/downgrade-to-free/"


class PaidPlanRequiresPaymentTests(TestCase):
    def setUp(self):
        self.org = _org()
        self.user = User.objects.get(email=EMAIL)
        # A real token, so the request resolves its business the way it does in
        # the app (on SQLite too).
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.user).access_token}")
        self.business = Plan.objects.get(slug="business")
        # start-trial falls back to a Postgres-only lookup for the business;
        # hand it the business so these tests also run on SQLite.
        resolver = patch("apps.subscriptions.views._resolve_org_for_user_raw", return_value=self.org)
        resolver.start()
        self.addCleanup(resolver.stop)

    def _post(self, url, plan=None):
        body = {"plan_id": str(plan.id)} if plan else {}
        return self.api.post(url, body, format="json", HTTP_X_ORGANISATION_ID=str(self.org.id))

    def _sub(self):
        self.org.refresh_from_db()
        sub = self.org.subscription
        sub.refresh_from_db()
        return sub

    def test_owner_cannot_upgrade_to_any_paid_plan_without_paying(self):
        before = self._sub().plan.slug
        for plan in Plan.objects.filter(is_active=True, price__gt=0):
            response = self._post(UPGRADE, plan)
            self.assertEqual(response.status_code, 402, plan.slug)
        self.assertEqual(self._sub().plan.slug, before)

    def test_a_plan_id_that_is_not_a_uuid_is_a_bad_request_not_a_server_error(self):
        for url in (UPGRADE, TRIAL, "/api/v1/subscriptions/initiate-payment/"):
            for bad in ("not-a-uuid", "12345", "", None):
                response = self.api.post(url, {"plan_id": bad}, format="json",
                                         HTTP_X_ORGANISATION_ID=str(self.org.id))
                self.assertEqual(response.status_code, 400, (url, bad, getattr(response, "data", None)))

    def test_owner_can_still_move_to_the_free_plan(self):
        SubscriptionService.upgrade_plan(self.org, self.business)
        response = self._post(UPGRADE, Plan.objects.get(slug="free"))
        self.assertEqual(response.status_code, 200)
        sub = self._sub()
        self.assertEqual(sub.plan.slug, "free")
        self.assertIsNone(sub.current_period_end)

    def test_staff_can_grant_a_paid_plan(self):
        User.objects.filter(pk=self.user.pk).update(is_superuser=True, is_staff=True)
        self.assertEqual(self._post(UPGRADE, self.business).status_code, 200)
        self.assertEqual(self._sub().plan.slug, "business")

    def test_free_downgrade_does_not_hand_out_a_second_trial(self):
        first = self._post(TRIAL, self.business)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(self._post(FREE).status_code, 200)
        response = self._post(TRIAL, self.business)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._sub().plan.slug, "free")

    def test_plan_not_on_sale_has_no_self_service_trial(self):
        for plan in Plan.objects.filter(is_active=True, is_public=False, price__gt=0).exclude(
            slug__startswith="partner-",
        ):
            self.assertEqual(self._post(TRIAL, plan).status_code, 400, plan.slug)

    def test_partner_trial_still_works(self):
        plan = Plan.objects.get(slug="partner-starter")
        response = self._post(TRIAL, plan)
        self.assertEqual(response.status_code, 201, response.data)

    @patch(GET)
    @patch(POST)
    def test_monthly_addon_payment_never_grants_a_year(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("one")
        monthly = PaymentEngine.initiate(self.org, "connector_addon", ("slack", "monthly"), EMAIL)
        PaymentHistory.objects.filter(provider_payment_id=monthly["reference"]).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )
        mock_get.return_value = _verify("abandoned")
        mock_post.return_value = _init_ok("two")
        PaymentEngine.initiate(self.org, "connector_addon", ("slack", "annual"), EMAIL)

        mock_get.return_value = _verify("success", monthly["amount_kobo"], self.org.id)
        PaymentEngine.activate(monthly["reference"])

        addon = ConnectorAddonSubscription.objects.get(organisation=self.org, connector_key="slack")
        self.assertEqual(addon.interval, "monthly")
        self.assertLess(addon.current_period_end - timezone.now(), timedelta(days=31))
