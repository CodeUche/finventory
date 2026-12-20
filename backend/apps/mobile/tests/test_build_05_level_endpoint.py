"""Step 5: the owner/admin level endpoint. Raise needs password (and 2-step), lowering is free and immediate."""

import json

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.models import AuditLog
from apps.notifications.models import Notification
from apps.tenancy.models import Membership

from .build_helpers import (
    BASE, PASSWORD, PHONE_ON, add_member, make_org, make_user, phone_for, turn_on_mfa,
)
import pyotp

CUSTOMERS = "/api/v1/customers/"


def desktop(user, org):
    res = APIClient().post("/api/v1/auth/login/", {"email": user.email, "password": PASSWORD}, format="json")
    assert res.status_code == 200, res.content
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}", HTTP_X_ORGANISATION_ID=str(org.id))
    return c


def err(res):
    return json.loads(res.content)["error"]["code"]


@override_settings(**PHONE_ON)
class LevelEndpointTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.staff = make_user("tunde")
        self.staff_m = add_member(self.org, self.staff, "manager", "off")
        self.admin = make_user("bisi")
        self.admin_m = add_member(self.org, self.admin, "admin", "off")
        self.owner_m = Membership.objects.get(user=self.owner, organisation=self.org)
        self.url = f"{BASE}/access/{self.staff_m.id}/"

    def test_everyone_starts_off_and_list_shows_it(self):
        res = desktop(self.owner, self.org).get(f"{BASE}/access/")
        self.assertEqual(res.status_code, 200)
        rows = json.loads(res.content)["results"]
        self.assertEqual({r["mobile_level"] for r in rows}, {"off"})
        self.assertEqual(len(rows), 3)

    def test_raise_needs_the_password(self):
        c = desktop(self.owner, self.org)
        r = c.patch(self.url, {"mobile_level": "view"}, format="json")
        self.assertEqual((r.status_code, err(r)), (400, "wrong_password"))
        r = c.patch(self.url, {"mobile_level": "view", "password": "nope"}, format="json")
        self.assertEqual((r.status_code, err(r)), (400, "wrong_password"))
        self.staff_m.refresh_from_db()
        self.assertEqual(self.staff_m.mobile_level, "off")
        r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.staff_m.refresh_from_db()
        self.assertEqual(self.staff_m.mobile_level, "view")

    @override_settings(MOBILE_LEVEL_RAISE_PER_HOUR=50)
    def test_wrong_passwords_lock_the_account_like_the_desktop(self):
        c = desktop(self.owner, self.org)
        for _ in range(5):
            c.patch(self.url, {"mobile_level": "view", "password": "bad"}, format="json")
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_locked)
        r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json")
        self.assertEqual((r.status_code, err(r)), (429, "account_locked"))

    def test_raise_is_limited_to_five_tries_an_hour(self):
        c = desktop(self.owner, self.org)
        with override_settings(MOBILE_LEVEL_RAISE_PER_HOUR=2):
            self.assertEqual(c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json").status_code, 200)
            self.assertEqual(c.patch(self.url, {"mobile_level": "full", "password": PASSWORD}, format="json").status_code, 200)
            r = c.patch(self.url, {"mobile_level": "off", "password": PASSWORD}, format="json")
            self.assertEqual(r.status_code, 200)   # lowering is not counted
            r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json")
            self.assertEqual((r.status_code, err(r)), (429, "too_many_attempts"))

    def test_two_step_code_needed_when_the_actor_has_it_on(self):
        secret = turn_on_mfa(self.owner)
        # desktop sign-in with 2-step on needs the challenge; use a forced login instead
        c = APIClient()
        c.force_authenticate(self.owner)
        c.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json")
        self.assertEqual((r.status_code, err(r)), (400, "invalid_code"))
        r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD, "mfa_code": "000000"}, format="json")
        self.assertEqual((r.status_code, err(r)), (400, "invalid_code"))
        r = c.patch(self.url, {"mobile_level": "view", "password": PASSWORD, "mfa_code": pyotp.TOTP(secret).now()},
                    format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_lowering_needs_nothing_and_cuts_the_phone_off_at_once(self):
        client, _ = phone_for(self.staff, self.org, "full", n=2)
        self.assertEqual(client.get(CUSTOMERS).status_code, 200)
        r = desktop(self.owner, self.org).patch(self.url, {"mobile_level": "off"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = client.get(CUSTOMERS)
        self.assertEqual((r.status_code, err(r)), (403, "mobile_access_off"))

    def test_audit_entry_and_notification_are_written(self):
        desktop(self.owner, self.org).patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json")
        log = AuditLog.objects.filter(model_name="tenancy.Membership.mobile_level", object_id=str(self.staff_m.id)).get()
        self.assertEqual(log.changes["mobile_level"], {"old": "off", "new": "view"})
        self.assertEqual(log.user_id, self.owner.id)
        self.assertTrue(Notification.objects.filter(recipient=self.staff, organisation=self.org,
                                                    title="Your phone access was changed").exists())

    def test_no_change_writes_nothing(self):
        desktop(self.owner, self.org).patch(self.url, {"mobile_level": "off"}, format="json")
        self.assertFalse(AuditLog.objects.filter(model_name="tenancy.Membership.mobile_level").exists())

    def test_bad_level_is_refused(self):
        r = desktop(self.owner, self.org).patch(self.url, {"mobile_level": "root", "password": PASSWORD}, format="json")
        self.assertEqual((r.status_code, err(r)), (400, "invalid_level"))

    def test_who_may_change_levels(self):
        # a manager cannot reach the endpoint at all
        r = desktop(self.staff, self.org).get(f"{BASE}/access/")
        self.assertEqual(r.status_code, 403)
        # an admin can change a manager but not an owner or another admin
        c = desktop(self.admin, self.org)
        self.assertEqual(c.patch(self.url, {"mobile_level": "view", "password": PASSWORD}, format="json").status_code, 200)
        for m in (self.owner_m, self.admin_m):
            r = c.patch(f"{BASE}/access/{m.id}/", {"mobile_level": "view", "password": PASSWORD}, format="json")
            self.assertEqual((r.status_code, err(r)), (403, "only_owner_can_change"))

    def test_employee_and_partner_contact_stay_off(self):
        emp = make_user("emp")
        m = add_member(self.org, emp, "employee", "off")
        r = desktop(self.owner, self.org).patch(f"{BASE}/access/{m.id}/", {"mobile_level": "view", "password": PASSWORD},
                                                format="json")
        self.assertEqual((r.status_code, err(r)), (400, "role_cannot_use_phone"))

    def test_another_business_membership_is_not_found(self):
        other_owner = make_user("zed")
        other_org = make_org("Zed Shop", other_owner)
        theirs = Membership.objects.get(user=other_owner, organisation=other_org)
        r = desktop(self.owner, self.org).patch(f"{BASE}/access/{theirs.id}/", {"mobile_level": "view", "password": PASSWORD},
                                                format="json")
        self.assertEqual(r.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.mobile_level, "off")
        # and the list never shows other businesses' people
        rows = json.loads(desktop(self.owner, self.org).get(f"{BASE}/access/").content)["results"]
        self.assertNotIn(str(other_owner.id), {r["user_id"] for r in rows})

    def test_a_phone_pass_cannot_change_levels(self):
        client, _ = phone_for(self.admin, self.org, "full", n=3)
        r = client.patch(self.url, {"mobile_level": "full", "password": PASSWORD}, format="json")
        self.assertEqual(r.status_code, 401)
        self.staff_m.refresh_from_db()
        self.assertEqual(self.staff_m.mobile_level, "off")

    def test_superuser_platform_staff_do_not_pass_without_membership(self):
        from apps.authentication.models import User
        root = make_user("root")
        User.objects.filter(pk=root.pk).update(is_superuser=True, is_staff=True)
        c = APIClient()
        c.force_authenticate(User.objects.get(pk=root.pk))
        c.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(c.get(f"{BASE}/access/").status_code, 403)
