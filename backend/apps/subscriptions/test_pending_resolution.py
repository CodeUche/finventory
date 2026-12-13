"""
Stuck-PENDING handling shared by all three payment kinds (subscription,
integration, connector add-on): see PaymentEngine._check_pending /
_settle_stale. Every scenario is run for each kind so the kinds cannot drift.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import requests
from django.test import TestCase
from django.utils import timezone

from apps.authentication.models import User
from apps.connectors.models import ConnectorAddonSubscription
from apps.subscriptions.models import (
    IntegrationProduct,
    OrganisationIntegrationEntitlement,
    PaymentHistory,
    Plan,
)
from apps.subscriptions.payment_engine import (
    PaymentAlreadyCompleted,
    PaymentEngine,
    PaymentInProgress,
)

POST = "apps.subscriptions.payment_engine.requests.post"
GET = "apps.subscriptions.payment_engine.requests.get"
EMAIL = "stuck@example.com"


def _org():
    from apps.tenancy.services import OrganisationService

    user = User.objects.create_user(
        email=EMAIL, password="TestPass123!", first_name="S", last_name="T", is_verified=True,
    )
    return OrganisationService.create_organisation(
        name="Stuck Org", owner=user, extra={"currency": "NGN", "country": "NG"},
    )


def _init_ok(code="code123"):
    resp = MagicMock(status_code=200)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "status": True,
        "data": {"authorization_url": f"https://checkout.paystack.com/{code}", "access_code": code},
    }
    return resp


def _verify(status, amount_kobo=0, org_id="", http=200, plan_id=None):
    resp = MagicMock(status_code=http)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "status": True,
        "data": {"status": status, "amount": amount_kobo, "metadata": {"org_id": str(org_id), **({"plan_id": str(plan_id)} if plan_id else {})}},
    }
    return resp


class PendingResolutionMixin:
    kind = None

    def _initiate(self):
        raise NotImplementedError

    def _grant_reached(self):
        """True when the purchase was granted (activation ran)."""
        raise NotImplementedError

    def _verify_success_payload(self, payment):
        raise NotImplementedError

    def _age(self, payment, minutes):
        PaymentHistory.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes),
        )

    def _rows(self):
        return PaymentHistory.objects.filter(kind=self.kind, organisation=self.org)

    # -- double click inside the window ------------------------------------
    @patch(GET)
    @patch(POST)
    def test_double_click_reuses_one_row(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("abc")
        first = self._initiate()
        second = self._initiate()
        self.assertEqual(first["reference"], second["reference"])
        self.assertEqual(second["access_code"], "abc")
        self.assertEqual(second["authorization_url"], first["authorization_url"])
        self.assertEqual(mock_post.call_count, 1)
        mock_get.assert_not_called()
        self.assertEqual(self._rows().count(), 1)

    @patch(POST)
    def test_click_before_first_initialize_finished_asks_to_wait(self, mock_post):
        mock_post.return_value = _init_ok()
        first = self._initiate()
        # Simulate the first click still talking to Paystack: no checkout data yet.
        self._rows().update(checkout_access_code="", checkout_url="")
        with self.assertRaises(PaymentInProgress):
            self._initiate()
        self.assertEqual(self._rows().count(), 1)
        self.assertEqual(self._rows().first().provider_payment_id, first["reference"])

    # -- stale pending ------------------------------------------------------
    @patch(GET)
    @patch(POST)
    def test_stale_pending_paystack_success_activates_without_second_charge(self, mock_post, mock_get):
        mock_post.return_value = _init_ok()
        first = self._initiate()
        old = self._rows().get()
        self._age(old, 10)
        mock_get.return_value = _verify(
            *self._verify_success_payload(old), plan_id=getattr(getattr(self, "plan", None), "id", None),
        )

        with self.assertRaises(PaymentAlreadyCompleted) as ctx:
            self._initiate()
        self.assertEqual(ctx.exception.code, "payment_already_completed")

        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.SUCCEEDED)
        self.assertEqual(old.provider_payment_id, first["reference"])
        self.assertTrue(self._grant_reached())
        self.assertEqual(mock_post.call_count, 1)  # no second initialize
        self.assertEqual(self._rows().count(), 1)

    @patch(GET)
    @patch(POST)
    def test_stale_pending_abandoned_fails_old_and_creates_new(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("one")
        first = self._initiate()
        old = self._rows().get()
        self._age(old, 10)
        mock_get.return_value = _verify("abandoned")
        mock_post.return_value = _init_ok("two")

        second = self._initiate()

        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.FAILED)
        self.assertNotEqual(second["reference"], first["reference"])
        self.assertEqual(second["access_code"], "two")
        self.assertEqual(self._rows().count(), 2)
        self.assertEqual(self._rows().filter(status=PaymentHistory.Status.PENDING).count(), 1)

    @patch(GET)
    @patch(POST)
    def test_stale_pending_unknown_to_paystack_fails_old_and_creates_new(self, mock_post, mock_get):
        mock_post.return_value = _init_ok()
        self._initiate()
        old = self._rows().get()
        self._age(old, 10)
        mock_get.return_value = MagicMock(status_code=404)
        self._initiate()
        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.FAILED)
        self.assertEqual(self._rows().filter(status=PaymentHistory.Status.PENDING).count(), 1)

    @patch(GET)
    @patch(POST)
    def test_verify_error_refuses_safely_and_keeps_old_pending(self, mock_post, mock_get):
        """Choice: if Paystack cannot be asked, we do NOT fail the old row and
        do NOT start a new one, because the old payment may have succeeded and
        a second charge must never be possible."""
        mock_post.return_value = _init_ok()
        self._initiate()
        old = self._rows().get()
        self._age(old, 10)
        mock_get.side_effect = requests.ConnectionError("down")

        with self.assertRaises(PaymentInProgress):
            self._initiate()

        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.PENDING)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(self._rows().count(), 1)

    @patch(GET)
    @patch(POST)
    def test_stale_but_paystack_still_processing_refuses(self, mock_post, mock_get):
        mock_post.return_value = _init_ok()
        self._initiate()
        old = self._rows().get()
        self._age(old, 10)
        mock_get.return_value = _verify("processing")
        with self.assertRaises(PaymentInProgress):
            self._initiate()
        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.PENDING)

    @patch(GET)
    @patch(POST)
    def test_processing_for_over_fifteen_minutes_is_given_up(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("one")
        self._initiate()
        old = self._rows().get()
        self._age(old, 30)
        mock_get.return_value = _verify("ongoing")
        mock_post.return_value = _init_ok("two")
        self._initiate()
        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.FAILED)

    @patch(GET)
    @patch(POST)
    def test_failed_initialize_does_not_block_next_click(self, mock_post, mock_get):
        mock_post.side_effect = requests.ConnectionError("down")
        with self.assertRaises(ValueError):
            self._initiate()
        self.assertEqual(self._rows().get().status, PaymentHistory.Status.FAILED)
        mock_post.side_effect = None
        mock_post.return_value = _init_ok()
        self._initiate()  # no "in progress" error
        self.assertEqual(self._rows().filter(status=PaymentHistory.Status.PENDING).count(), 1)

    @patch(GET)
    @patch(POST)
    def test_other_org_pending_never_considered(self, mock_post, mock_get):
        """Tenant isolation: org B's stale pending row is not touched or
        reused when org A clicks."""
        mock_post.return_value = _init_ok()
        self._initiate()
        mine = self._rows().get()
        self._age(mine, 10)
        mock_get.return_value = _verify("abandoned")

        other = self._make_other()
        other_result = other()
        self.assertNotEqual(other_result["reference"], mine.provider_payment_id)
        mine.refresh_from_db()
        self.assertEqual(mine.status, PaymentHistory.Status.PENDING)
        mock_get.assert_not_called()


class SubscriptionPendingTests(PendingResolutionMixin, TestCase):
    kind = PaymentHistory.Kind.SUBSCRIPTION

    def setUp(self):
        self.org = _org()
        self.plan = Plan.objects.get(slug="professional")

    def _initiate(self):
        return PaymentEngine.initiate(self.org, self.kind, self.plan, EMAIL)

    def _grant_reached(self):
        self.org.refresh_from_db()
        return self.org.subscription.status == "active"

    def _verify_success_payload(self, payment):
        return "success", int(self.plan.price * 100), self.org.id

    def _make_other(self):
        from apps.tenancy.services import OrganisationService

        u = User.objects.create_user(
            email="other@example.com", password="TestPass123!", first_name="O", last_name="T",
            is_verified=True,
        )
        org = OrganisationService.create_organisation(
            name="Other Org", owner=u, extra={"currency": "NGN", "country": "NG"},
        )
        return lambda: PaymentEngine.initiate(org, self.kind, self.plan, "other@example.com")

    @patch(GET)
    @patch(POST)
    def test_different_plan_inside_window_is_not_handed_old_checkout(self, mock_post, mock_get):
        other_plan = Plan.objects.exclude(pk=self.plan.pk).exclude(price=0).filter(is_active=True).first()
        self.assertIsNotNone(other_plan)
        mock_post.return_value = _init_ok("one")
        first = self._initiate()
        mock_get.return_value = _verify("abandoned")
        mock_post.return_value = _init_ok("two")
        second = PaymentEngine.initiate(self.org, self.kind, other_plan, EMAIL)
        self.assertNotEqual(first["reference"], second["reference"])


class IntegrationPendingTests(PendingResolutionMixin, TestCase):
    kind = PaymentHistory.Kind.INTEGRATION

    def setUp(self):
        self.org = _org()
        self.product, _ = IntegrationProduct.objects.get_or_create(
            key="zapier", defaults={"name": "Zapier Connector", "price": Decimal("5000.00")},
        )
        # Pre-existing PENDING entitlement so the in-flight guard path (the
        # `not created` branch) is exercised on the very first click too.
        OrganisationIntegrationEntitlement.objects.get_or_create(
            organisation=self.org, product=self.product,
            defaults={"status": OrganisationIntegrationEntitlement.Status.PENDING},
        )

    def _initiate(self):
        return PaymentEngine.initiate(self.org, self.kind, self.product, EMAIL)

    def _grant_reached(self):
        return OrganisationIntegrationEntitlement.objects.get(
            organisation=self.org, product=self.product,
        ).status == OrganisationIntegrationEntitlement.Status.ACTIVE

    def _verify_success_payload(self, payment):
        return "success", int(self.product.price * 100), self.org.id

    def _make_other(self):
        from apps.tenancy.services import OrganisationService

        u = User.objects.create_user(
            email="other@example.com", password="TestPass123!", first_name="O", last_name="T",
            is_verified=True,
        )
        org = OrganisationService.create_organisation(
            name="Other Org", owner=u, extra={"currency": "NGN", "country": "NG"},
        )
        return lambda: PaymentEngine.initiate(org, self.kind, self.product, "other@example.com")


class ConnectorAddonPendingTests(PendingResolutionMixin, TestCase):
    kind = PaymentHistory.Kind.CONNECTOR_ADDON

    def setUp(self):
        self.org = _org()
        self.key = "slack"

    def _initiate(self):
        return PaymentEngine.initiate(self.org, self.kind, (self.key, "monthly"), EMAIL)

    def _grant_reached(self):
        return ConnectorAddonSubscription.objects.get(
            organisation=self.org, connector_key=self.key,
        ).status == ConnectorAddonSubscription.Status.ACTIVE

    def _verify_success_payload(self, payment):
        return "success", int(payment.expected_amount * 100), self.org.id

    def _make_other(self):
        from apps.tenancy.services import OrganisationService

        u = User.objects.create_user(
            email="other@example.com", password="TestPass123!", first_name="O", last_name="T",
            is_verified=True,
        )
        org = OrganisationService.create_organisation(
            name="Other Org", owner=u, extra={"currency": "NGN", "country": "NG"},
        )
        return lambda: PaymentEngine.initiate(org, self.kind, (self.key, "monthly"), "other@example.com")
