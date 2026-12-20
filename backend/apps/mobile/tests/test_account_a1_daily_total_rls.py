"""mobile_mobiledailytotal is under row-level security: another business cannot read or write its rows.

Skipped on SQLite. Run: pytest -c pytest_postgres.ini apps/mobile/tests/test_account_a1_daily_total_rls.py
"""

import unittest
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, connection
from django.db.utils import DatabaseError
from django.test import TestCase

from apps.core.rls_testing import as_app_role
from apps.core.tenant_context import organisation_context
from apps.mobile.models import MobileDailyTotal

from .build_helpers import make_org, make_user


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL to exercise row-level security")
class DailyTotalRlsTest(TestCase):
    def setUp(self):
        self.ada = make_user("ada")
        self.zed = make_user("zed")
        self.org_a = make_org("Ada Shop", self.ada)
        self.org_b = make_org("Zed Shop", self.zed)
        MobileDailyTotal.objects.create(user=self.ada, organisation=self.org_a, day=date(2026, 12, 20),
                                        total=Decimal("100.00"), entries=1)

    def test_table_has_row_level_security_switched_on(self):
        with connection.cursor() as cur:
            cur.execute("SELECT relrowsecurity FROM pg_class WHERE relname = 'mobile_mobiledailytotal'")
            self.assertTrue(cur.fetchone()[0])

    def test_a_cross_business_read_returns_nothing(self):
        with as_app_role():
            with organisation_context(self.org_a.id):
                self.assertEqual(MobileDailyTotal.objects.count(), 1)
            with organisation_context(self.org_b.id):
                self.assertEqual(MobileDailyTotal.objects.count(), 0)
                self.assertFalse(MobileDailyTotal.objects.filter(user=self.ada).exists())

    def test_a_write_for_another_business_is_refused_and_updates_touch_nothing(self):
        with as_app_role():
            with organisation_context(self.org_b.id):
                with self.assertRaises((DatabaseError, IntegrityError)):
                    from django.db import transaction
                    with transaction.atomic():
                        MobileDailyTotal.objects.create(user=self.ada, organisation=self.org_a,
                                                        day=date(2026, 12, 21), total=Decimal("1.00"), entries=1)
                self.assertEqual(MobileDailyTotal.objects.update(total=Decimal("0.00")), 0)
        self.assertEqual(MobileDailyTotal.objects.get(organisation=self.org_a).total, Decimal("100.00"))

    def test_no_business_set_means_no_rows(self):
        from apps.core.middleware import SENTINEL, _set_org
        with as_app_role():
            _set_org(SENTINEL)
            self.assertEqual(MobileDailyTotal.objects.count(), 0)
