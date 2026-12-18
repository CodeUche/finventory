"""Partner annual plans: migration, tier mapping and the real payment path."""

import importlib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import TestCase
from django.utils import timezone

from apps.subscriptions.models import PaymentHistory, Plan, Subscription
from apps.subscriptions.payment_engine import PaymentEngine
from apps.subscriptions.services import PaystackSubscriptionService
from apps.subscriptions.test_pending_resolution import EMAIL, GET, POST, _init_ok, _org, _verify
from apps.tenancy.models import PartnerProfile

migration = importlib.import_module("apps.subscriptions.migrations.0027_partner_annual_plans")

EXPECTED = {
    # annual slug: (monthly slug, price, tier, client limit, commission rate)
    "partner-starter-annual": ("partner-starter", Decimal("360000"), "starter", 10, Decimal("5.00")),
    "partner-pro-annual": ("partner-pro", Decimal("900000"), "pro", 30, Decimal("7.50")),
    "partner-agency-annual": ("partner-agency", Decimal("1800000"), "agency", 999999, Decimal("10.00")),
}
MONTHLY = {
    "partner-starter": ("starter", 10, Decimal("5.00")),
    "partner-pro": ("pro", 30, Decimal("7.50")),
    "partner-agency": ("agency", 999999, Decimal("10.00")),
}


class MigrationTests(TestCase):
    def test_annual_plans_exist_with_the_agreed_prices(self):
        for slug, (monthly_slug, price, *_rest) in EXPECTED.items():
            annual = Plan.objects.get(slug=slug)
            monthly = Plan.objects.get(slug=monthly_slug)
            self.assertEqual(annual.interval, "annual", slug)
            self.assertEqual(annual.price, price, slug)
            # 12 x monthly, no discount.
            self.assertEqual(annual.price, monthly.price * 12, slug)
            self.assertEqual(annual.trial_days, 0, slug)
            self.assertTrue(annual.is_active and annual.is_public, slug)
            self.assertEqual(annual.features, monthly.features, slug)

    def test_running_it_again_changes_nothing(self):
        before = list(Plan.objects.order_by("slug").values_list("slug", "price", "name"))
        migration.apply(django_apps, None)
        self.assertEqual(before, list(Plan.objects.order_by("slug").values_list("slug", "price", "name")))

    def test_existing_plans_keep_their_prices(self):
        # Prices of the plans that existed before are not edited by the migration.
        self.assertEqual(Plan.objects.get(slug="partner-pro").price, Decimal("75000"))
        self.assertEqual(Plan.objects.get(slug="partner-starter").price, Decimal("30000"))
        self.assertEqual(Plan.objects.get(slug="partner-agency").price, Decimal("150000"))
        self.assertEqual(Plan.objects.get(slug="professional-annual").interval, "annual")

    def test_reverse_deletes_unused_plans_and_keeps_used_ones_off_sale(self):
        org = _org()
        used = Plan.objects.get(slug="partner-pro-annual")
        sub = org.subscription
        sub.plan = used
        sub.save(update_fields=["plan"])
        migration.reverse_migration(django_apps, None)
        self.assertFalse(Plan.objects.filter(slug__in=["partner-starter-annual", "partner-agency-annual"]).exists())
        used.refresh_from_db()
        self.assertFalse(used.is_public or used.is_active)
        migration.apply(django_apps, None)
        self.assertTrue(Plan.objects.filter(slug="partner-starter-annual").exists())


class TierMappingTests(TestCase):
    def test_all_six_partner_slugs_map_to_their_tier(self):
        slugs = {**{s: v for s, v in MONTHLY.items()},
                 **{s: v[2:] for s, v in EXPECTED.items()}}
        for slug, (tier, limit, rate) in slugs.items():
            org = _org() if not hasattr(self, "_org") else self._org
            self._org = org
            PaystackSubscriptionService._provision_partner_profile(org, Plan.objects.get(slug=slug))
            profile = PartnerProfile.objects.get(user=org.owner)
            self.assertEqual((profile.tier, profile.max_clients, profile.commission_rate), (tier, limit, rate), slug)


class AnnualPartnerPaymentTests(TestCase):
    def setUp(self):
        self.org = _org()

    def _pay(self, plan, code):
        with patch(POST) as post, patch(GET):
            post.return_value = _init_ok(code)
            init = PaymentEngine.initiate(self.org, "subscription", plan, EMAIL)
        self.assertEqual(init["amount_kobo"], int(plan.price * 100))
        with patch(GET) as get:
            get.return_value = _verify("success", init["amount_kobo"], self.org.id, plan_id=plan.id)
            PaymentEngine.activate(init["reference"])
            PaymentEngine.activate(init["reference"])  # verify plus webhook
        PaymentHistory.objects.filter(provider_payment_id=init["reference"]).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )
        self.org.refresh_from_db()
        sub = self.org.subscription
        sub.refresh_from_db()
        return init, sub

    def test_each_annual_partner_plan_activates_for_a_year_once(self):
        for n, (slug, (_m, price, tier, limit, rate)) in enumerate(EXPECTED.items()):
            plan = Plan.objects.get(slug=slug)
            init, sub = self._pay(plan, f"pa{n}")
            self.assertEqual(sub.plan_id, plan.id, slug)
            self.assertEqual(sub.status, Subscription.Status.ACTIVE, slug)
            # A plan change starts from now and grants a full year.
            self.assertLess(abs(sub.current_period_end - (timezone.now() + timedelta(days=365))), timedelta(seconds=60), slug)
            profiles = PartnerProfile.objects.filter(user=self.org.owner)
            self.assertEqual(profiles.count(), 1, slug)
            p = profiles.get()
            self.assertEqual((p.tier, p.max_clients, p.commission_rate), (tier, limit, rate), slug)
            paid = PaymentHistory.objects.get(provider_payment_id=init["reference"])
            self.assertEqual(paid.amount, price, slug)
            self.assertEqual(paid.status, PaymentHistory.Status.SUCCEEDED, slug)

    def test_annual_partner_renewal_stacks(self):
        plan = Plan.objects.get(slug="partner-pro-annual")
        _, sub = self._pay(plan, "pr1")
        first_end = sub.current_period_end
        _, sub = self._pay(plan, "pr2")
        self.assertEqual(sub.current_period_end, first_end + timedelta(days=365))
