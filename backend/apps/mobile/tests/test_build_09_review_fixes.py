"""Step 9: fixes from the security code review (exports by query key, reports, business header, bodies, counters)."""

import json

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.customers.models import Customer
from apps.mobile import allowlist

from .build_helpers import BASE, PASSWORD, PHONE_ON, add_member, make_org, make_user, phone_client, phone_for

READS = ["/api/v1/customers/", "/api/v1/expenses/", "/api/v1/sales/invoices/", "/api/v1/inventory/products/",
         "/api/v1/notifications/", "/api/v1/reports/sales/", "/api/v1/reports/cash-flow/"]


def code(res):
    b = json.loads(res.content or b"null")
    return b["error"]["code"] if isinstance(b, dict) and "error" in b else None


@override_settings(**PHONE_ON)
class ReviewFixesTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        Customer.objects.create(organisation=self.org, name="Mama Nkechi", email="n@example.com", phone="0800")
        self.client_, self.data = phone_for(self.owner, self.org, "view")

    def test_file_downloads_and_unknown_keys_are_refused_on_every_read(self):
        for url in READS:
            for bad in ("dl=csv", "dl=xlsx", "dl=CSV", "format=csv", "export=1", "anything_new=1"):
                r = self.client_.get(f"{url}?{bad}")
                self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"), (url, bad))
                self.assertEqual(r["Content-Type"].split(";")[0], "application/json", (url, bad))

    def test_normal_screen_keys_still_work(self):
        r = self.client_.get("/api/v1/customers/?page=1&page_size=10&search=Mama&ordering=name")
        self.assertEqual(r.status_code, 200, r.content)

    def test_desktop_export_still_works(self):
        web = APIClient()
        web.force_authenticate(self.owner)
        web.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        r = web.get("/api/v1/customers/?dl=csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r["Content-Type"])
        self.assertIn(b"Mama Nkechi", r.content)

    def test_a_file_reply_is_replaced_by_the_guard_even_if_a_view_slips(self):
        from django.http import HttpRequest, HttpResponse
        from apps.mobile.middleware import MobileResponseGuardMiddleware

        def view(request):
            return HttpResponse("a,b\n1,2", content_type="text/csv")

        req = HttpRequest()
        req.mobile_entry = object()
        out = MobileResponseGuardMiddleware(view)(req)
        self.assertEqual(out.status_code, 403)
        self.assertNotIn(b"1,2", out.content)
        plain = HttpRequest()                      # not a phone request: untouched
        self.assertEqual(MobileResponseGuardMiddleware(view)(plain).status_code, 200)

    def test_reports_that_name_people_are_not_on_the_phone(self):
        for name in ("TopCustomersView", "SalesByCustomerView", "SalesByProductView", "ARAgingView",
                     "APAgingView", "InventoryValuationView"):
            self.assertNotIn(("apps.reports.views." + name, "get"), allowlist.ALLOWLIST, name)
        for url in ("top-customers", "sales-by-customer", "ar-aging", "ap-aging"):
            r = self.client_.get(f"/api/v1/reports/{url}/")
            self.assertEqual((r.status_code, code(r)), (403, "mobile_endpoint_not_allowed"), url)

    def test_report_replies_hold_only_whitelisted_keys(self):
        for key, spec in (("sales/", allowlist.OUT_REPORT_SALES), ("cash-flow/", allowlist.OUT_REPORT_CASHFLOW),
                          ("vat-summary/", allowlist.OUT_REPORT_VAT)):
            r = self.client_.get("/api/v1/reports/" + key)
            body = json.loads(r.content)
            rows = body if isinstance(body, list) else [body]
            for row in rows:
                self.assertTrue(set(row) <= set(spec), (key, set(row) - set(spec)))
        pnl = json.loads(self.client_.get("/api/v1/reports/pnl/").content)
        self.assertNotIn("ledger_reconciliation", pnl)
        self.assertNotIn("sales_not_in_books", pnl)

    def test_level_endpoints_need_the_business_header(self):
        res = APIClient().post("/api/v1/auth/login/", {"email": self.owner.email, "password": PASSWORD}, format="json")
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")          # no header
        self.assertEqual(c.get(f"{BASE}/access/").status_code, 400)
        self.assertEqual(c.patch(f"{BASE}/access/00000000-0000-0000-0000-000000000000/",
                                 {"mobile_level": "off"}, format="json").status_code, 400)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}", HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(c.get(f"{BASE}/access/").status_code, 200)

    def test_a_non_object_body_gives_400_not_500(self):
        c = APIClient()
        for url in ("auth/login/", "auth/mfa/verify/", "auth/refresh/"):
            for payload in ([1, 2], "text", 5):
                r = c.post(f"{BASE}/{url}", payload, format="json")
                self.assertEqual((r.status_code, code(r)), (400, "invalid_body"), (url, payload))

    def test_wrong_passwords_count_with_a_database_side_increment(self):
        c = APIClient()
        for _ in range(3):
            c.post(f"{BASE}/auth/login/", {"email": self.owner.email, "password": "bad",
                                           "device": {"device_id": "install-00000009", "name": "x",
                                                      "platform": "android", "app_version": "1"}}, format="json")
        self.assertEqual(User.objects.get(pk=self.owner.pk).failed_login_attempts, 3)
        from apps.mobile import services
        stale = User.objects.get(pk=self.owner.pk)
        other = User.objects.get(pk=self.owner.pk)       # two copies read at the same moment
        services.record_failed_password(stale)
        services.record_failed_password(other)
        self.assertEqual(User.objects.get(pk=self.owner.pk).failed_login_attempts, 5)
        self.assertTrue(User.objects.get(pk=self.owner.pk).is_locked)

    def test_wrong_code_counter_counts_every_guess(self):
        from apps.mobile import services
        for _ in range(4):
            services._atomic_incr("probe:key", 60)
        self.assertEqual(cache.get("probe:key"), 4)
