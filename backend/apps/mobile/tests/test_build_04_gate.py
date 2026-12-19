"""Step 4: the gate. Deny by default, levels read live, one canonical business, partner and superuser refusals."""

import json
import uuid
from datetime import date

from django.core import signing
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.customers.models import Customer
from apps.mobile import allowlist
from apps.mobile.models import MobileSession
from apps.subscriptions.models import Plan, Subscription
from apps.tenancy.models import Membership

from .build_helpers import (
    BASE, PASSWORD, PHONE_ON, add_member, device, make_org, make_user, phone_client, phone_for, phone_login,
)

CUSTOMERS = "/api/v1/customers/"


def code(res):
    body = json.loads(res.content or b"null")
    return body.get("error", {}).get("code") if isinstance(body, dict) else None


def body(res):
    return json.loads(res.content)


@override_settings(**PHONE_ON)
class GateTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        self.cust = Customer.objects.create(organisation=self.org, name="Mama Nkechi", email="n@example.com",
                                            phone="0800", address="Lagos", notes="private note")

    # ── the list itself ──
    def test_allowlist_is_well_formed(self):
        self.assertEqual(allowlist.validate_allowlist(), [])

    def test_every_entry_has_an_output_rule_and_writes_have_input_rules(self):
        for key, entry in allowlist.ALLOWLIST.items():
            self.assertIsNotNone(entry.output, key)
            if entry.level == "full":
                self.assertTrue(entry.input_fields, key)
                self.assertTrue(entry.needs_key, key)

    # ── levels, read live ──
    def test_level_off_view_full(self):
        # sign-in itself is refused at off, so build the pass at view first
        Membership.objects.filter(user=self.owner).update(mobile_level="view")
        res, _ = phone_login(self.owner.email)
        client = phone_client(res.data["tokens"]["access"], self.org.id)
        self.assertEqual(client.get(CUSTOMERS).status_code, 200)
        Membership.objects.filter(user=self.owner).update(mobile_level="off")
        r = client.get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_access_off"))         # felt on the very next request
        Membership.objects.filter(user=self.owner).update(mobile_level="view")
        sale = "/api/v1/sales/invoices/"
        r = client.post(sale, {}, format="json", HTTP_IDEMPOTENCY_KEY="k1")
        self.assertEqual((r.status_code, code(r)), (403, "mobile_level_too_low"))
        Membership.objects.filter(user=self.owner).update(mobile_level="full")
        r = client.post(sale, {}, format="json", HTTP_IDEMPOTENCY_KEY="k1")
        self.assertNotEqual(code(r), "mobile_level_too_low")          # past the level check (the body is empty)
        self.assertEqual(r.status_code, 400)

    def test_mark_read_is_the_one_write_allowed_at_view(self):
        client, _ = phone_for(self.owner, self.org, "view")
        r = client.post("/api/v1/notifications/mark_all_read/")
        self.assertEqual(r.status_code, 200, r.content)

    # ── deny by default ──
    def test_not_on_the_list_is_refused_whatever_the_level(self):
        client, _ = phone_for(self.owner, self.org, "full")
        attempts = [
            ("get", f"{CUSTOMERS}{self.cust.id}/statement/"),
            ("patch", f"{CUSTOMERS}{self.cust.id}/"),
            ("put", f"{CUSTOMERS}{self.cust.id}/"),
            ("delete", f"{CUSTOMERS}{self.cust.id}/"),
            ("patch", "/api/v1/sales/invoices/9b2c1f0e-0000-4000-8000-000000000001/"),
            ("post", "/api/v1/sales/invoices/9b2c1f0e-0000-4000-8000-000000000001/void/"),
            ("get", "/api/v1/accounting/accounts/"),
            ("get", "/api/v1/tenancy/memberships/"),
            ("get", "/api/v1/payroll/employees/"),
            ("post", "/api/v1/inventory/movements/adjust/"),
            ("get", "/api/v1/subscriptions/plans/"),
        ]
        for method, path in attempts:
            r = getattr(client, method)(path, {}, format="json", HTTP_IDEMPOTENCY_KEY="k")
            self.assertEqual(r.status_code, 403, (method, path, r.status_code))
            self.assertEqual(code(r), "mobile_endpoint_not_allowed", (method, path))

    def test_options_and_exports_are_refused(self):
        client, _ = phone_for(self.owner, self.org, "full")
        self.assertEqual(code(client.options(CUSTOMERS)), "mobile_endpoint_not_allowed")
        r = client.get(CUSTOMERS + "?format=excel")
        self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"))
        r = client.get("/api/v1/reports/sales/?format=pdf")
        self.assertEqual(r.status_code, 403)

    def test_head_rides_with_get(self):
        client, _ = phone_for(self.owner, self.org, "view")
        self.assertEqual(client.head(CUSTOMERS).status_code, 200)

    def test_format_suffix_urls_do_not_slip_past(self):
        client, _ = phone_for(self.owner, self.org, "full")
        r = client.delete(f"{CUSTOMERS}{self.cust.id}.json")
        self.assertEqual(r.status_code, 403)

    # ── the business ──
    def test_business_header_must_be_present_and_canonical(self):
        _, data = phone_for(self.owner, self.org, "full")
        access = data["tokens"]["access"]
        none = phone_client(access)
        self.assertEqual(code(none.get(CUSTOMERS)), "organisation_required")
        for bad in (str(self.org.id).upper(), f" {self.org.id}", f"{self.org.id} ", str(self.org.id).replace("-", ""),
                    f"{self.org.id},{self.org.id}"):
            c = APIClient()
            c.credentials(HTTP_AUTHORIZATION=f"Mobile {access}", HTTP_X_ORGANISATION_ID=bad)
            self.assertEqual(code(c.get(CUSTOMERS)), "organisation_required", repr(bad))
        other = make_org("Other", make_user("zed"))
        c = phone_client(access, self.org.id)
        self.assertEqual(code(c.get(f"{CUSTOMERS}?org={other.id}")), "organisation_required")
        self.assertEqual(c.get(f"{CUSTOMERS}?org={self.org.id}").status_code, 200)

    def test_other_businesses_stay_closed(self):
        _, data = phone_for(self.owner, self.org, "full")
        access = data["tokens"]["access"]
        stranger = make_user("zed2")
        theirs = make_org("Zed Shop", stranger)
        Customer.objects.create(organisation=theirs, name="Their Customer")
        # not a member of theirs at all
        r = phone_client(access, theirs.id).get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (403, "not_a_member"))
        # member of theirs, but the owner left the phone Off for this person
        add_member(theirs, self.owner, "manager", "off")
        r = phone_client(access, theirs.id).get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_access_off"))
        # member of theirs at View: sees THEIR customers only through THEIR header, never ours
        Membership.objects.filter(user=self.owner, organisation=theirs).update(mobile_level="view")
        r = phone_client(access, theirs.id).get(CUSTOMERS)
        self.assertEqual(r.status_code, 200, r.content)
        names = [c["name"] for c in body(r)["results"]]
        self.assertEqual(names, ["Their Customer"])
        names = [c["name"] for c in body(phone_client(access, self.org.id).get(CUSTOMERS))["results"]]
        self.assertEqual(names, ["Mama Nkechi"])

    def test_removed_member_is_refused_at_once(self):
        staff = make_user("tunde")
        add_member(self.org, staff, "manager", "full")
        client, _ = phone_for(staff, self.org, "full", n=2)
        r = client.get(CUSTOMERS)
        self.assertEqual(r.status_code, 200, r.content)
        Membership.objects.filter(user=staff, organisation=self.org).update(is_active=False)
        r = client.get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (403, "not_a_member"))

    def test_partner_plan_business_is_refused(self):
        client, _ = phone_for(self.owner, self.org, "full")
        sub = Subscription.objects.filter(organisation=self.org).first()
        sub.plan = Plan.objects.get(slug="partner-agency")
        sub.save()
        r = client.get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (403, "mobile_not_available_for_account"))

    def test_roles_that_never_reach_the_phone(self):
        emp = make_user("emp2")
        add_member(self.org, emp, "employee", "off")
        res, _ = phone_login(emp.email)
        self.assertEqual(res.status_code, 403)

    # ── the pass ──
    def test_old_pass_stops_working_when_the_session_is_revoked(self):
        client, data = phone_for(self.owner, self.org, "full")
        MobileSession.objects.update(state="revoked")
        self.assertEqual(code(client.get(CUSTOMERS)), "mobile_session_ended")

    def test_garbled_and_foreign_passes_are_refused(self):
        _, data = phone_for(self.owner, self.org, "full")
        good = data["tokens"]["access"]
        for bad in ("m1.garbage", good[:-3] + "xyz", "plain", ""):
            r = phone_client(bad, self.org.id).get(CUSTOMERS)
            self.assertEqual(r.status_code, 401, bad)
        # a pass signed with the WEB secret key (same salt) is not accepted
        from django.conf import settings
        sess = MobileSession.objects.get()
        forged = "m1." + signing.dumps({"s": str(sess.id), "u": str(self.owner.id), "v": 0, "aud": "audity-mobile"},
                                      key=settings.SECRET_KEY, salt="audity.mobile.access.v1", compress=False)
        self.assertEqual(phone_client(forged, self.org.id).get(CUSTOMERS).status_code, 401)

    def test_pass_older_than_ten_minutes_is_refused(self):
        _, data = phone_for(self.owner, self.org, "full")
        with override_settings(MOBILE_ACCESS_SECONDS=-1):
            r = phone_client(data["tokens"]["access"], self.org.id).get(CUSTOMERS)
        self.assertEqual(r.status_code, 401)

    def test_pass_and_web_token_are_not_interchangeable(self):
        _, data = phone_for(self.owner, self.org, "full")
        access = data["tokens"]["access"]
        # a phone pass sent as a Bearer token is not a web token
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {access}", HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(c.get(CUSTOMERS).status_code, 401)
        # the level endpoints accept only a web token
        c2 = phone_client(access, self.org.id)
        self.assertEqual(c2.get(f"{BASE}/access/").status_code, 401)

    def test_switch_off_refuses_every_pass(self):
        client, _ = phone_for(self.owner, self.org, "full")
        with override_settings(MOBILE_API_ENABLED=False):
            r = client.get(CUSTOMERS)
        self.assertEqual((r.status_code, code(r)), (503, "mobile_disabled"))

    def test_user_made_superuser_after_sign_in_is_refused(self):
        client, _ = phone_for(self.owner, self.org, "full")
        User.objects.filter(pk=self.owner.pk).update(is_superuser=True)
        self.assertEqual(client.get(CUSTOMERS).status_code, 403)

    def test_password_change_kills_the_pass_at_once(self):
        client, _ = phone_for(self.owner, self.org, "full")
        User.objects.filter(pk=self.owner.pk).update(token_version=5)
        self.assertEqual(client.get(CUSTOMERS).status_code, 401)

    # ── what leaves ──
    def test_phone_reply_is_cut_to_the_whitelist_and_desktop_is_not(self):
        client, _ = phone_for(self.owner, self.org, "full")
        phone_row = body(client.get(CUSTOMERS))["results"][0]
        self.assertEqual(set(phone_row) - set(allowlist.OUT_CUSTOMER), set())
        for hidden in ("notes", "contact_person", "credit_score", "receivable_account", "receivable_account_code"):
            self.assertNotIn(hidden, phone_row)
        web = APIClient()
        web.force_authenticate(self.owner)
        web.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        web_row = body(web.get(CUSTOMERS))["results"][0]
        for shown in ("notes", "contact_person", "credit_score", "receivable_account_code"):
            self.assertIn(shown, web_row)

    def test_pagination_wrapper_survives_and_detail_is_cut(self):
        client, _ = phone_for(self.owner, self.org, "full")
        page = body(client.get(CUSTOMERS))
        self.assertEqual({"count", "next", "previous", "results"}, set(page))
        detail = body(client.get(f"{CUSTOMERS}{self.cust.id}/"))
        self.assertNotIn("notes", detail)
        self.assertEqual(detail["name"], "Mama Nkechi")

    def test_payroll_and_leave_notifications_are_hidden_from_the_phone(self):
        from apps.notifications.models import Notification
        for cat in ("payroll", "leave", "sales"):
            Notification.objects.create(organisation=self.org, recipient=self.owner, category=cat, title=f"{cat} note")
        client, _ = phone_for(self.owner, self.org, "view")
        titles = {n["title"] for n in body(client.get("/api/v1/notifications/"))["results"]}
        self.assertEqual(titles, {"sales note"})
        self.assertEqual(body(client.get("/api/v1/notifications/unread_count/"))["count"], 1)
        web = APIClient()
        web.force_authenticate(self.owner)
        web.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(len(body(web.get("/api/v1/notifications/"))["results"]), 3)

    def test_desktop_login_still_works_after_the_new_auth_class(self):
        res = APIClient().post("/api/v1/auth/login/", {"email": self.owner.email, "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}", HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(c.get(CUSTOMERS).status_code, 200)
