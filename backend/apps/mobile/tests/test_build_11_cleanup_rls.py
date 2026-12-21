"""The phone's daily-totals cleanup under row-level security, as the non-owner database role.

Skipped on SQLite. Run: pytest -c pytest_postgres.ini apps/mobile/tests/test_build_11_cleanup_rls.py
"""

import unittest
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role
from apps.core.tenant_context import organisation_context
from apps.mobile.cleanup import cleanup_mobile_sessions
from apps.mobile.models import MobileDailyTotal

from .build_helpers import make_org, make_user


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL to exercise row-level security")
class DailyTotalCleanupUnderRlsTest(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.ada, self.zed = make_user("ada"), make_user("zed")
        self.org_a, self.org_b = make_org("Ada Shop", self.ada), make_org("Zed Shop", self.zed)
        mk = lambda u, o, days: MobileDailyTotal.objects.create(
            user=u, organisation=o, day=today - timedelta(days=days), total=Decimal("5.00"), entries=1)
        self.old_a, self.recent_a = mk(self.ada, self.org_a, 120), mk(self.ada, self.org_a, 10)
        self.old_b, self.recent_b = mk(self.zed, self.org_b, 120), mk(self.zed, self.org_b, 10)

    def _ids(self):
        return set(MobileDailyTotal.objects.values_list("id", flat=True))

    def test_without_a_business_the_app_role_can_delete_nothing(self):
        """Control: proves the policy is really on, so the next test is not passing by accident."""
        with as_app_role():
            _set_org(SENTINEL)
            self.assertEqual(MobileDailyTotal.objects.filter(day__lt=timezone.localdate()).delete()[0], 0)
        self.assertEqual(len(self._ids()), 4)

    def test_one_business_cannot_delete_another_businesss_old_rows(self):
        with as_app_role(), organisation_context(self.org_b.id):
            self.assertEqual(MobileDailyTotal.objects.filter(pk=self.old_a.pk).delete()[0], 0)
        self.assertIn(self.old_a.id, self._ids())

    def test_cleanup_as_the_app_role_removes_old_rows_in_every_business_and_keeps_recent_ones(self):
        with as_app_role():
            result = cleanup_mobile_sessions()
        self.assertEqual(result["daily_totals"], 2)
        self.assertEqual(self._ids(), {self.recent_a.id, self.recent_b.id})
