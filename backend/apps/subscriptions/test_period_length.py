"""A paid purchase grants the plan's own period: 30 days monthly, 365 annual."""

from datetime import timedelta

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.subscriptions.models import PaymentHistory, Plan, Subscription
from apps.subscriptions.services import (
    PaystackSubscriptionService,
    SubscriptionService,
    paid_period,
    period_days,
)
from apps.subscriptions.payment_engine import PaymentEngine
from apps.subscriptions.test_pending_resolution import EMAIL, GET, POST, _init_ok, _org, _verify

SLOP = timedelta(seconds=30)


class PeriodTests(TestCase):
    def setUp(self):
        self.org = _org()
        self.pro = Plan.objects.get(slug="professional")
        self.pro_annual = Plan.objects.get(slug="professional-annual")
        self.business_annual = Plan.objects.get(slug="business-annual")

    def _sub(self):
        self.org.refresh_from_db()
        sub = self.org.subscription
        sub.refresh_from_db()
        return sub

    def _pay(self, plan, ref):
        PaystackSubscriptionService._activate_subscription(self.org, plan, ref, int(plan.price * 100))
        return self._sub()

    def assertAbout(self, actual, expected):
        self.assertLess(abs(actual - expected), SLOP)

    def test_period_days(self):
        self.assertEqual(period_days(self.pro), 30)
        self.assertEqual(period_days(self.pro_annual), 365)

    def test_monthly_payment_grants_30_days(self):
        sub = self._pay(self.pro, "m-1")
        self.assertAbout(sub.current_period_end - sub.current_period_start, timedelta(days=30))

    def test_annual_payment_grants_365_days(self):
        sub = self._pay(self.pro_annual, "a-1")
        self.assertEqual(sub.plan_id, self.pro_annual.id)
        self.assertAbout(sub.current_period_end - sub.current_period_start, timedelta(days=365))
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=365))

    def test_renewal_stacks_from_current_end(self):
        self._pay(self.pro_annual, "a-1")
        sub = self._sub()
        # 40 days left on the year.
        sub.current_period_end = timezone.now() + timedelta(days=40)
        sub.save(update_fields=["current_period_end"])
        old_end = sub.current_period_end
        sub = self._pay(self.pro_annual, "a-2")
        self.assertEqual(sub.current_period_start, old_end)
        self.assertEqual(sub.current_period_end, old_end + timedelta(days=365))

    def test_monthly_renewal_stacks_30_days(self):
        self._pay(self.pro, "m-1")
        old_end = self._sub().current_period_end
        sub = self._pay(self.pro, "m-2")
        self.assertEqual(sub.current_period_end, old_end + timedelta(days=30))

    def test_lapsed_renewal_starts_from_now(self):
        self._pay(self.pro_annual, "a-1")
        sub = self._sub()
        sub.current_period_end = timezone.now() - timedelta(days=3)
        sub.save(update_fields=["current_period_end"])
        sub = self._pay(self.pro_annual, "a-2")
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=365))

    def test_past_due_renewal_starts_from_now(self):
        self._pay(self.pro, "m-1")
        sub = self._sub()
        sub.status = Subscription.Status.PAST_DUE
        sub.current_period_end = timezone.now() + timedelta(days=10)
        sub.save(update_fields=["status", "current_period_end"])
        sub = self._pay(self.pro, "m-2")
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=30))

    def test_upgrade_monthly_to_annual_starts_now_with_full_year(self):
        self._pay(self.pro, "m-1")
        sub = self._pay(self.business_annual, "a-1")
        self.assertEqual(sub.plan_id, self.business_annual.id)
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=365))

    def test_annual_to_monthly_gets_30_days_from_now(self):
        self._pay(self.pro_annual, "a-1")
        sub = self._pay(self.pro, "m-1")
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=30))

    def test_trial_converts_from_now_not_from_trial_end(self):
        sub = self._sub()
        sub.status = Subscription.Status.TRIALING
        sub.plan = self.pro_annual
        sub.current_period_end = timezone.now() + timedelta(days=5)
        sub.save(update_fields=["status", "plan", "current_period_end"])
        sub = self._pay(self.pro_annual, "a-1")
        self.assertEqual(sub.status, Subscription.Status.ACTIVE)
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=365))

    def test_credit_only_renewal_uses_plan_interval(self):
        # upgrade_plan is what a fully covered commission credit calls.
        SubscriptionService.upgrade_plan(self.org, self.pro_annual)
        sub = self._sub()
        self.assertAbout(sub.current_period_end, timezone.now() + timedelta(days=365))
        old_end = sub.current_period_end
        SubscriptionService.upgrade_plan(self.org, self.pro_annual)
        self.assertEqual(self._sub().current_period_end, old_end + timedelta(days=365))

    def test_credit_only_monthly_is_30_days(self):
        SubscriptionService.upgrade_plan(self.org, self.pro)
        self.assertAbout(self._sub().current_period_end, timezone.now() + timedelta(days=30))

    def test_paid_period_with_no_subscription(self):
        now = timezone.now()
        start, end = paid_period(None, self.pro_annual, now)
        self.assertEqual((start, end), (now, now + timedelta(days=365)))


class EnginePaymentPeriodTests(TestCase):
    """The real checkout path: the period follows the payment's own plan."""

    def setUp(self):
        self.org = _org()
        self.pro = Plan.objects.get(slug="professional")
        self.pro_annual = Plan.objects.get(slug="professional-annual")

    def _sub(self):
        self.org.refresh_from_db()
        sub = self.org.subscription
        sub.refresh_from_db()
        return sub

    def _initiate(self, plan, code):
        with patch(POST) as post, patch(GET):
            post.return_value = _init_ok(code)
            return PaymentEngine.initiate(self.org, "subscription", plan, EMAIL)

    def _activate(self, init, plan):
        with patch(GET) as get:
            get.return_value = _verify("success", init["amount_kobo"], self.org.id, plan_id=plan.id)
            return PaymentEngine.activate(init["reference"])

    def test_annual_checkout_grants_a_year_and_a_replay_does_not_stack(self):
        init = self._initiate(self.pro_annual, "an1")
        self._activate(init, self.pro_annual)
        first_end = self._sub().current_period_end
        self.assertLess(abs(first_end - (timezone.now() + timedelta(days=365))), SLOP)
        # Verify and webhook can both arrive for one payment.
        self._activate(init, self.pro_annual)
        self.assertEqual(self._sub().current_period_end, first_end)

    def test_a_newer_monthly_click_does_not_shorten_an_annual_payment(self):
        annual_init = self._initiate(self.pro_annual, "an2")
        PaymentHistory.objects.filter(provider_payment_id=annual_init["reference"]).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )
        # The buyer then clicks the monthly plan in another tab; Paystack
        # reports the first checkout as abandoned at that moment.
        with patch(GET) as get, patch(POST) as post:
            get.return_value = _verify("abandoned")
            post.return_value = _init_ok("mo2")
            PaymentEngine.initiate(self.org, "subscription", self.pro, EMAIL)
        self._activate(annual_init, self.pro_annual)
        sub = self._sub()
        self.assertEqual(sub.plan_id, self.pro_annual.id)
        self.assertLess(abs(sub.current_period_end - (timezone.now() + timedelta(days=365))), SLOP)

    def test_second_annual_payment_stacks_on_the_first(self):
        first = self._initiate(self.pro_annual, "an3")
        self._activate(first, self.pro_annual)
        end_one = self._sub().current_period_end
        PaymentHistory.objects.filter(provider_payment_id=first["reference"]).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )
        second = self._initiate(self.pro_annual, "an4")
        self._activate(second, self.pro_annual)
        self.assertEqual(self._sub().current_period_end, end_one + timedelta(days=365))


class PartnerPlanPaymentTests(TestCase):
    """Paying for a partner plan activates it and provisions the partner profile."""

    def setUp(self):
        self.org = _org()

    def _pay(self, plan, code):
        with patch(POST) as post, patch(GET):
            post.return_value = _init_ok(code)
            init = PaymentEngine.initiate(self.org, "subscription", plan, EMAIL)
        with patch(GET) as get:
            get.return_value = _verify("success", init["amount_kobo"], self.org.id, plan_id=plan.id)
            PaymentEngine.activate(init["reference"])
            # Verify and webhook can both arrive for the same payment.
            PaymentEngine.activate(init["reference"])
        PaymentHistory.objects.filter(provider_payment_id=init["reference"]).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )

    def test_each_partner_plan_activates_and_provisions_once(self):
        from decimal import Decimal

        from apps.tenancy.models import PartnerProfile

        expected = {
            "partner-starter": ("starter", Decimal("5.00")),
            "partner-pro": ("pro", Decimal("7.50")),
            "partner-agency": ("agency", Decimal("10.00")),
        }
        for n, (slug, (tier, rate)) in enumerate(expected.items()):
            plan = Plan.objects.get(slug=slug)
            self._pay(plan, f"pp{n}")
            self.org.refresh_from_db()
            sub = self.org.subscription
            sub.refresh_from_db()
            self.assertEqual(sub.plan_id, plan.id, slug)
            self.assertEqual(sub.status, Subscription.Status.ACTIVE, slug)
            profiles = PartnerProfile.objects.filter(user=self.org.owner)
            self.assertEqual(profiles.count(), 1, slug)
            self.assertEqual(profiles.get().tier, tier, slug)
            self.assertEqual(profiles.get().commission_rate, rate, slug)
            self.assertTrue(profiles.get().is_active, slug)
            self.assertEqual(
                PaymentHistory.objects.filter(
                    organisation=self.org, status=PaymentHistory.Status.SUCCEEDED,
                    description__contains=plan.name,
                ).count(), 1, slug,
            )
