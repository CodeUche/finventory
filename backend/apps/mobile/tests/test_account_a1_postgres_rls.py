"""Delete-my-account, reset and plan status as the NON-owner database role (row-level security on).

Skipped on SQLite. Run: pytest -c pytest_postgres.ini apps/mobile/tests/test_account_a1_postgres_rls.py
"""

import json
import re
import unittest
from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.rls_testing import as_app_role
from apps.customers.models import Customer
from apps.mobile import account
from apps.mobile.account_models import AccountDeletionRequest

from .build_helpers import BASE, PASSWORD, PHONE_ON, device, make_org, make_user, phone_client, phone_login

MAIL = dict(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL to exercise row-level security")
@override_settings(**PHONE_ON, **MAIL)
class AccountUnderRlsTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("ada")
        self.org = make_org("Ada Shop", self.user)
        self.second = make_user("bola")
        from .build_helpers import add_member
        add_member(self.org, self.second, "owner", "off")
        Customer.objects.create(organisation=self.org, name="Keep me")
        from apps.tenancy.models import Membership
        Membership.objects.filter(user=self.user).update(mobile_level="full")

    def test_reset_then_delete_then_anonymise(self):
        with as_app_role():
            api = APIClient()
            self.assertEqual(api.post(f"{BASE}/auth/password-reset/", {"email": self.user.email}, format="json").status_code, 200)
            c = re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)
            r = api.post(f"{BASE}/auth/password-reset/confirm/", {"email": self.user.email, "code": c,
                         "new_password": "BrandNewPass123", "confirm_password": "BrandNewPass123"}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            res, _ = phone_login(self.user.email, device(1), password="BrandNewPass123")
            self.assertEqual(res.status_code, 200, res.content)
            ph = phone_client(res.data["tokens"]["access"], self.org.id)
            self.assertEqual(ph.get(f"{BASE}/plan/").status_code, 200)
            g = ph.get(f"{BASE}/account/delete/")
            self.assertEqual((g.status_code, json.loads(g.content)["sole_owner_of"]), (200, []))
            r = ph.post(f"{BASE}/account/delete/", {"password": "BrandNewPass123"}, format="json")
            self.assertEqual((r.status_code, json.loads(r.content)), (202, {"code_sent": True, "code_minutes": 15}))
            c2 = re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)
            r = ph.post(f"{BASE}/account/delete/", {"password": "BrandNewPass123", "email_code": c2}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(ph.get(f"{BASE}/me/").status_code, 401)
            done = account.finalize_due_deletions(now=timezone.now() + timedelta(days=31))
            self.assertEqual(done, 1)
            # the membership change must have really happened under row-level security (not 0 rows silently)
            from django.db import connection as _c
            from apps.core.middleware import _set_org, _set_user
            _set_user(str(self.user.pk))
            _set_org(str(self.org.id))
            from apps.tenancy.models import Membership as _M
            self.assertFalse(_M.objects.get(user=self.user, organisation=self.org).is_active)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Deleted")
        self.assertEqual(AccountDeletionRequest.objects.get(user=self.user).state, "done")
        self.assertTrue(Customer.objects.filter(organisation=self.org, name="Keep me").exists())
        from apps.tenancy.models import Membership
        self.assertFalse(Membership.objects.get(user=self.user, organisation=self.org).is_active)
        self.assertTrue(Membership.objects.get(user=self.second, organisation=self.org).is_active)
