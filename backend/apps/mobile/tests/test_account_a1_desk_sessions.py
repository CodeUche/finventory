"""Owner/admin view of one person's phones (desktop token only)."""

import json
import unittest
import uuid

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings

from apps.core.models import AuditLog
from apps.core.rls_testing import as_app_role
from apps.mobile.models import MobileSession
from apps.tenancy.models import Membership

from .build_helpers import BASE, PHONE_ON, add_member, device, make_org, make_user, phone_for
from .test_build_05_level_endpoint import desktop


def body(res):
    return json.loads(res.content or b"null")


def err(res):
    return body(res)["error"]["code"]


@override_settings(**PHONE_ON)
class DeskSessionsTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.staff = make_user("tunde")
        self.staff_m = add_member(self.org, self.staff, "manager", "full")
        self.admin = make_user("bisi")
        self.admin_m = add_member(self.org, self.admin, "admin", "full")
        self.owner_m = Membership.objects.get(user=self.owner, organisation=self.org)
        self.ph1, _ = phone_for(self.staff, self.org, "full", n=1)
        self.ph2, _ = phone_for(self.staff, self.org, "full", n=2)
        self.base = f"{BASE}/access/{self.staff_m.id}/sessions/"

    def test_owner_lists_the_persons_phones_without_address_or_this_phone_flag(self):
        r = desktop(self.owner, self.org).get(self.base)
        self.assertEqual(r.status_code, 200, r.content)
        rows = body(r)["results"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row), {"id", "device_name", "platform", "app_version", "signed_in_at", "last_used_at"})
            self.assertIn(row["platform"], ("android", "ios"))

    def test_owner_signs_one_phone_out(self):
        c = desktop(self.owner, self.org)
        sid = body(c.get(self.base))["results"][0]["id"]
        r = c.delete(f"{self.base}{sid}/")
        self.assertEqual((r.status_code, body(r)), (200, {"signed_out": True}))
        self.assertEqual(MobileSession.objects.get(pk=sid).state, "revoked")
        self.assertEqual(len(body(c.get(self.base))["results"]), 1)
        self.assertEqual(self.ph1.get(f"{BASE}/me/").status_code + self.ph2.get(f"{BASE}/me/").status_code, 401 + 200)
        self.assertTrue(AuditLog.objects.filter(model_name="mobile/session", object_id=str(self.staff_m.id)).exists())

    def test_session_of_someone_else_or_unknown_is_404(self):
        mine, _ = phone_for(self.owner, self.org, "full", n=3)
        owners_sid = str(MobileSession.objects.get(user=self.owner).id)
        c = desktop(self.owner, self.org)
        self.assertEqual(c.delete(f"{self.base}{owners_sid}/").status_code, 404)
        self.assertEqual(c.delete(f"{self.base}{uuid.uuid4()}/").status_code, 404)
        self.assertEqual(MobileSession.objects.get(pk=owners_sid).state, "active")

    def test_revoke_all_returns_count(self):
        r = desktop(self.owner, self.org).post(f"{self.base}revoke-all/", {}, format="json")
        self.assertEqual((r.status_code, body(r)), (200, {"signed_out": 2}))
        self.assertEqual(self.ph1.get(f"{BASE}/me/").status_code, 401)
        r = desktop(self.owner, self.org).post(f"{self.base}revoke-all/", {}, format="json")
        self.assertEqual(body(r), {"signed_out": 0})

    def test_a_person_in_another_business_is_404_on_all_three(self):
        other_owner = make_user("zed")
        other = make_org("Zed Shop", other_owner)
        c = desktop(other_owner, other)
        sid = str(MobileSession.objects.filter(user=self.staff).first().id)
        self.assertEqual(c.get(self.base).status_code, 404)
        self.assertEqual(c.delete(f"{self.base}{sid}/").status_code, 404)
        self.assertEqual(c.post(f"{self.base}revoke-all/", {}, format="json").status_code, 404)
        self.assertEqual(MobileSession.objects.filter(user=self.staff, state="active").count(), 2)

    def test_removed_member_is_404(self):
        Membership.objects.filter(pk=self.staff_m.pk).update(is_active=False)
        self.assertEqual(desktop(self.owner, self.org).get(self.base).status_code, 404)

    def test_phone_pass_is_refused(self):
        for method, url in (("get", self.base), ("post", f"{self.base}revoke-all/"),
                            ("delete", f"{self.base}{uuid.uuid4()}/")):
            r = getattr(self.ph1, method)(url)
            self.assertIn(r.status_code, (401, 403), (method, r.status_code))
        self.assertEqual(MobileSession.objects.filter(user=self.staff, state="active").count(), 2)

    def test_a_manager_cannot_use_it_and_header_is_required(self):
        r = desktop(self.staff, self.org).get(self.base)
        self.assertEqual(r.status_code, 403)
        c = desktop(self.owner, self.org)
        c.credentials(HTTP_AUTHORIZATION=c._credentials["HTTP_AUTHORIZATION"])
        self.assertEqual(c.get(self.base).status_code, 400)

    def test_admin_can_act_on_staff_but_not_on_owner_or_admin(self):
        adm = desktop(self.admin, self.org)
        self.assertEqual(adm.get(self.base).status_code, 200)
        self.assertEqual(adm.post(f"{self.base}revoke-all/", {}, format="json").status_code, 200)
        owner_phone, _ = phone_for(self.owner, self.org, "full", n=4)
        admin_phone, _ = phone_for(self.admin, self.org, "full", n=5)
        for m in (self.owner_m, self.admin_m):
            url = f"{BASE}/access/{m.id}/sessions/"
            sid = str(MobileSession.objects.filter(user=m.user).first().id)
            r = adm.post(f"{url}revoke-all/", {}, format="json")
            self.assertEqual((r.status_code, err(r)), (403, "only_owner_can_change"))
            r = adm.delete(f"{url}{sid}/")
            self.assertEqual((r.status_code, err(r)), (403, "only_owner_can_change"))
        self.assertEqual(owner_phone.get(f"{BASE}/me/").status_code, 200)
        self.assertEqual(admin_phone.get(f"{BASE}/me/").status_code, 200)

    def test_owner_can_sign_out_an_admin(self):
        admin_phone, _ = phone_for(self.admin, self.org, "full", n=5)
        r = desktop(self.owner, self.org).post(f"{BASE}/access/{self.admin_m.id}/sessions/revoke-all/", {}, format="json")
        self.assertEqual((r.status_code, body(r)), (200, {"signed_out": 1}))
        self.assertEqual(admin_phone.get(f"{BASE}/me/").status_code, 401)


@unittest.skipUnless(connection.vendor == "postgresql", "needs PostgreSQL to exercise row-level security")
@override_settings(**PHONE_ON)
class DeskSessionsUnderRlsTest(TestCase):
    def test_own_business_only_as_the_app_role(self):
        cache.clear()
        owner = make_user("ada")
        org = make_org("Ada Shop", owner)
        staff = make_user("tunde")
        sm = add_member(org, staff, "manager", "full")
        phone_for(staff, org, "full", n=1)
        other_owner = make_user("zed")
        other = make_org("Zed Shop", other_owner)
        with as_app_role():
            c = desktop(owner, org)
            r = c.get(f"{BASE}/access/{sm.id}/sessions/")
            self.assertEqual((r.status_code, len(body(r)["results"])), (200, 1), r.content)
            r = c.post(f"{BASE}/access/{sm.id}/sessions/revoke-all/", {}, format="json")
            self.assertEqual((r.status_code, body(r)), (200, {"signed_out": 1}), r.content)
            c2 = desktop(other_owner, other)
            self.assertEqual(c2.get(f"{BASE}/access/{sm.id}/sessions/").status_code, 404)
