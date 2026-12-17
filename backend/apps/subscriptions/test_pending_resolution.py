"""
Stuck-PENDING handling shared by all three payment kinds (subscription,
integration, connector add-on): see PaymentEngine._check_pending /
_settle_stale. Every scenario is run for each kind so the kinds cannot drift.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import requests
from django.db import connection
from django.test import TestCase, override_settings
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
    PaymentNeedsSupport,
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


def _error_response(http, message):
    resp = MagicMock(status_code=http)
    resp.raise_for_status.side_effect = requests.HTTPError(f"{http} error")
    resp.json.return_value = {"status": False, "message": message}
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

    def _reset_grant(self):
        """Undo a grant so the same scenario can be replayed."""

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
    def _first_click_then_age(self, mock_post, minutes=10, code="one"):
        mock_post.return_value = _init_ok(code)
        first = self._initiate()
        old = self._rows().get()
        self._age(old, minutes)
        return first, old

    @patch(GET)
    @patch(POST)
    def test_stale_pending_paystack_success_activates_without_second_charge(self, mock_post, mock_get):
        first, old = self._first_click_then_age(mock_post)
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

    def _assert_reopened(self, mock_post, mock_get, minutes=10):
        first, old = self._first_click_then_age(mock_post, minutes)
        again = self._initiate()
        self.assertEqual(again["reference"], first["reference"])
        self.assertEqual(again["access_code"], first["access_code"])
        self.assertEqual(again["authorization_url"], first["authorization_url"])
        self.assertEqual(again["amount_kobo"], first["amount_kobo"])
        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.PENDING)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(self._rows().count(), 1)

    @patch(GET)
    @patch(POST)
    def test_abandoned_reopens_the_same_reference(self, mock_post, mock_get):
        mock_get.return_value = _verify("abandoned")
        self._assert_reopened(mock_post, mock_get)

    @patch(GET)
    @patch(POST)
    def test_processing_reopens_the_same_reference(self, mock_post, mock_get):
        mock_get.return_value = _verify("processing")
        self._assert_reopened(mock_post, mock_get, minutes=60)

    @patch(GET)
    @patch(POST)
    def test_verify_unreachable_reopens_the_same_reference(self, mock_post, mock_get):
        mock_get.side_effect = requests.ConnectionError("down")
        self._assert_reopened(mock_post, mock_get)

    @patch(GET)
    @patch(POST)
    def test_other_400_is_unknown_and_reopens_the_same_reference(self, mock_post, mock_get):
        mock_get.return_value = _error_response(400, "Invalid key")
        self._assert_reopened(mock_post, mock_get)

    def _assert_replaced(self, mock_post, minutes=10):
        first, old = self._first_click_then_age(mock_post, minutes)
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
    def test_failed_at_paystack_gets_a_new_reference(self, mock_post, mock_get):
        mock_get.return_value = _verify("failed")
        self._assert_replaced(mock_post)

    @patch(GET)
    @patch(POST)
    def test_not_found_as_404_is_dead(self, mock_post, mock_get):
        mock_get.return_value = _error_response(404, "Transaction reference not found")
        self._assert_replaced(mock_post)

    @patch(GET)
    @patch(POST)
    def test_not_found_as_400_is_dead(self, mock_post, mock_get):
        mock_get.return_value = _error_response(400, "Transaction reference not found")
        self._assert_replaced(mock_post)

    @patch(GET)
    @patch(POST)
    def test_no_pending_row_outlives_the_age_limit(self, mock_post, mock_get):
        for answer in (_verify("abandoned"), _verify("ongoing"), _error_response(400, "Invalid key")):
            PaymentHistory.objects.all().delete()
            mock_get.return_value = answer
            self._assert_replaced(mock_post, minutes=25 * 60)

    @patch(GET)
    @patch(POST)
    def test_row_without_stored_checkout_is_replaced_when_abandoned(self, mock_post, mock_get):
        """Rows stuck before this fix have nothing to reopen."""
        first, old = self._first_click_then_age(mock_post)
        self._rows().update(checkout_access_code="", checkout_url="")
        mock_get.return_value = _verify("abandoned")
        mock_post.return_value = _init_ok("two")
        self.assertNotEqual(self._initiate()["reference"], first["reference"])

    @patch(GET)
    @patch(POST)
    def test_row_without_stored_checkout_still_processing_is_refused_briefly(self, mock_post, mock_get):
        first, old = self._first_click_then_age(mock_post)
        self._rows().update(checkout_access_code="", checkout_url="")
        mock_get.return_value = _verify("processing")
        with self.assertRaises(PaymentInProgress):
            self._initiate()
        self._age(old, 30)
        mock_post.return_value = _init_ok("two")
        self.assertNotEqual(self._initiate()["reference"], first["reference"])

    @patch(GET)
    @patch(POST)
    def test_webhook_settling_during_the_check_is_reported_as_paid(self, mock_post, mock_get):
        first, old = self._first_click_then_age(mock_post)
        paid = _verify(
            *self._verify_success_payload(old), plan_id=getattr(getattr(self, "plan", None), "id", None),
        )
        for answer in ("abandoned", "failed"):
            calls = []

            def verify(url, **kwargs):
                calls.append(url)
                if len(calls) == 1:  # our check; the webhook lands meanwhile
                    PaymentEngine.activate(first["reference"])
                    return _verify(answer)
                return paid

            mock_get.side_effect = verify
            PaymentHistory.objects.filter(pk=old.pk).update(status=PaymentHistory.Status.PENDING)
            self._reset_grant()
            with self.assertRaises(PaymentAlreadyCompleted):
                self._initiate()
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(self._rows().count(), 1)

    def _underpaid(self):
        return _verify(
            "success", 100, self.org.id, plan_id=getattr(getattr(self, "plan", None), "id", None),
        )

    @patch(GET)
    @patch(POST)
    def test_paid_but_rejected_never_offers_a_second_charge(self, mock_post, mock_get):
        first, old = self._first_click_then_age(mock_post)
        mock_get.return_value = self._underpaid()
        with self.assertLogs("apps.subscriptions.payment_engine", level="ERROR") as logs:
            with self.assertRaises(PaymentNeedsSupport) as ctx:
                self._initiate()
        self.assertEqual(ctx.exception.code, "payment_needs_support")
        self.assertIn(first["reference"], str(ctx.exception))
        self.assertIn("PAID BUT NOT ACTIVATED", "".join(logs.output))
        self.assertNotIn("sk_", "".join(logs.output))
        for _ in range(2):
            with self.assertRaises(PaymentNeedsSupport):
                self._initiate()
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(self._rows().count(), 1)

        # Support re-verifies successfully: the block is gone.
        mock_get.return_value = _verify(
            *self._verify_success_payload(old), plan_id=getattr(getattr(self, "plan", None), "id", None),
        )
        PaymentEngine.activate(first["reference"])
        old.refresh_from_db()
        self.assertEqual(old.status, PaymentHistory.Status.SUCCEEDED)
        self.assertTrue(old.description.startswith("Pending payment") or old.description.startswith("Payment"))

    @patch(GET)
    @patch(POST)
    def test_rejected_by_webhook_also_blocks_a_second_charge(self, mock_post, mock_get):
        first, _old = self._first_click_then_age(mock_post, minutes=0)
        mock_get.return_value = self._underpaid()
        with self.assertRaises(PaymentNeedsSupport):
            PaymentEngine.activate(first["reference"])
        with self.assertRaises(PaymentNeedsSupport):
            self._initiate()
        self.assertEqual(mock_post.call_count, 1)

    @patch(GET)
    @patch(POST)
    def test_missing_secret_key_leaves_no_pending_row(self, mock_post, mock_get):
        with override_settings(PAYSTACK_SECRET_KEY=""):
            with self.assertRaises(ValueError):
                self._initiate()
        self.assertEqual(self._rows().filter(status=PaymentHistory.Status.PENDING).count(), 0)

    @patch(POST)
    def test_insert_without_the_new_columns_still_works(self, mock_post):
        """Old code (rolling deploy, rollback) does not send these columns."""
        mock_post.return_value = _init_ok()
        self._initiate()
        source = self._rows().get()
        new_id = uuid.uuid4()
        skipped = {"id", "provider_payment_id", "checkout_access_code", "checkout_url"}
        cols = [f.column for f in PaymentHistory._meta.concrete_fields if f.column not in skipped]
        col_sql = ", ".join(connection.ops.quote_name(c) for c in cols)
        pk = PaymentHistory._meta.pk
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO subscriptions_paymenthistory (id, provider_payment_id, {col_sql}) "
                f"SELECT %s, %s, {col_sql} FROM subscriptions_paymenthistory WHERE id = %s",
                [
                    pk.get_db_prep_value(new_id, connection), "OLD-CODE-INSERT",
                    pk.get_db_prep_value(source.pk, connection),
                ],
            )
        row = PaymentHistory.objects.get(provider_payment_id="OLD-CODE-INSERT")
        self.assertEqual((row.checkout_access_code, row.checkout_url), ("", ""))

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


    @patch(GET)
    @patch(POST)
    def test_paid_for_a_plan_since_retired_never_charges_again(self, mock_post, mock_get):
        other_plan = Plan.objects.exclude(pk=self.plan.pk).exclude(price=0).filter(is_active=True).first()
        _first, old = self._first_click_then_age(mock_post)
        mock_get.return_value = _verify(*self._verify_success_payload(old), plan_id=self.plan.id)
        Plan.objects.filter(pk=self.plan.pk).update(is_active=False)
        with self.assertRaises(PaymentNeedsSupport):
            PaymentEngine.initiate(self.org, self.kind, other_plan, EMAIL)
        self.assertEqual(mock_post.call_count, 1)

    def _spend_credit(self, amount):
        from apps.tenancy.models import CommissionLedger, PartnerProfile

        self.org.refresh_from_db()
        partner, _ = PartnerProfile.objects.get_or_create(
            user=User.objects.get(email=EMAIL),
        )
        CommissionLedger.objects.create(
            partner_profile=partner,
            event_type=CommissionLedger.EventType.CREDIT_APPLIED,
            commission_amount=-amount,
            status=CommissionLedger.Status.CONFIRMED,
            applied_to_sub=self.org.subscription,
        )

    @patch(GET)
    @patch(POST)
    def test_applied_credit_lowers_the_charge_and_activation_accepts_it(self, mock_post, mock_get):
        credit = Decimal("1000.50")
        self._spend_credit(credit)
        mock_post.return_value = _init_ok()
        result = self._initiate()
        expected_kobo = int((self.plan.price - credit) * 100)
        self.assertEqual(result["amount_kobo"], expected_kobo)
        self.assertEqual(mock_post.call_args.kwargs["json"]["amount"], expected_kobo)
        mock_get.return_value = _verify("success", expected_kobo, self.org.id, plan_id=self.plan.id)
        payment = PaymentEngine.activate(result["reference"])
        self.assertEqual(payment.status, PaymentHistory.Status.SUCCEEDED)
        self.assertEqual(payment.amount, self.plan.price - credit)
        # Used once: the next renewal is full price.
        self.assertEqual(self._initiate()["amount_kobo"], int(self.plan.price * 100))

    @patch(POST)
    def test_credit_that_already_renewed_the_plan_is_not_discounted_again(self, mock_post):
        """A credit-only renewal records a payment row (see commission/apply)."""
        self._spend_credit(self.plan.price)
        PaymentHistory.objects.create(
            kind=PaymentHistory.Kind.SUBSCRIPTION, organisation=self.org,
            subscription=self.org.subscription, provider="commission_credit",
            provider_payment_id="CREDIT-PAID-TEST", expected_amount=self.plan.price,
            amount=Decimal("0"), status=PaymentHistory.Status.SUCCEEDED,
            description="Paid with commission credit",
        )
        mock_post.return_value = _init_ok()
        self.assertEqual(self._initiate()["amount_kobo"], int(self.plan.price * 100))

    @patch(GET)
    @patch(POST)
    def test_ongoing_after_closing_does_not_block_another_plan(self, mock_post, mock_get):
        """Paystack says "ongoing" for a form that was opened and closed."""
        other_plan = Plan.objects.exclude(pk=self.plan.pk).exclude(price=0).filter(is_active=True).first()
        for credit in (None, Decimal("500")):
            PaymentHistory.objects.all().delete()
            if credit:
                self._spend_credit(credit)
            mock_post.return_value = _init_ok(f"first{credit}")
            first = self._initiate()
            mock_get.return_value = _verify("ongoing")
            self.assertEqual(self._initiate()["reference"], first["reference"])
            mock_post.return_value = _init_ok(f"other{credit}")
            second = PaymentEngine.initiate(self.org, self.kind, other_plan, EMAIL)
            self.assertNotEqual(second["reference"], first["reference"])
            expected = other_plan.price - (credit or 0)
            self.assertEqual(second["amount_kobo"], int(expected * 100))

    @patch(GET)
    @patch(POST)
    def test_credit_survives_abandoned_checkout_and_free_downgrade(self, mock_post, mock_get):
        from apps.subscriptions.services import SubscriptionService

        credit = Decimal("1000")
        self._spend_credit(credit)
        mock_post.return_value = _init_ok("one")
        self._initiate()
        SubscriptionService.activate_free_plan(self.org)
        self.org.refresh_from_db()
        PaymentHistory.objects.all().delete()
        self.assertEqual(self._initiate()["amount_kobo"], int((self.plan.price - credit) * 100))

    @patch(GET)
    @patch(POST)
    def test_old_full_price_tab_does_not_use_up_the_credit(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("full")
        full = self._initiate()
        self._spend_credit(Decimal("1000"))
        mock_get.return_value = _verify("success", full["amount_kobo"], self.org.id, plan_id=self.plan.id)
        PaymentEngine.activate(full["reference"])
        mock_post.return_value = _init_ok("next")
        self.assertEqual(self._initiate()["amount_kobo"], int((self.plan.price - 1000) * 100))

    @patch(GET)
    @patch(POST)
    def test_hold_is_released_when_paystack_says_reversed(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("one")
        first = self._initiate()
        mock_get.return_value = self._underpaid()
        with self.assertRaises(PaymentNeedsSupport):
            PaymentEngine.activate(first["reference"])
        with self.assertRaises(PaymentNeedsSupport):
            self._initiate()
        mock_get.return_value = _verify("reversed")
        mock_post.return_value = _init_ok("two")
        self.assertNotEqual(self._initiate()["reference"], first["reference"])

    @patch(GET)
    @patch(POST)
    def test_hold_is_released_when_a_reverify_sees_reversed(self, mock_post, mock_get):
        mock_post.return_value = _init_ok("one")
        first = self._initiate()
        mock_get.return_value = self._underpaid()
        with self.assertRaises(PaymentNeedsSupport):
            PaymentEngine.activate(first["reference"])
        mock_get.return_value = _verify("reversed")
        with self.assertRaises(ValueError):
            PaymentEngine.activate(first["reference"])
        row = PaymentHistory.objects.get(provider_payment_id=first["reference"])
        self.assertEqual(row.description, f"Pending payment for {self.plan.name} plan")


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

    def _reset_grant(self):
        OrganisationIntegrationEntitlement.objects.filter(organisation=self.org).update(
            status=OrganisationIntegrationEntitlement.Status.PENDING,
        )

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

    def _reset_grant(self):
        ConnectorAddonSubscription.objects.filter(organisation=self.org).update(
            status=ConnectorAddonSubscription.Status.INCOMPLETE,
        )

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
