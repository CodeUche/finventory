"""
QA: tests added after the security code review (security_code_review.md).
 - finding 2: reports that list named customers are not for phones
 - finding 3: the level endpoints need X-Organisation-ID
 - finding 4: a body that is not an object gives 400, never 500
"""

import json

from rest_framework.test import APIClient

from apps.mobile.allowlist import ALLOWLIST
from apps.tenancy.models import Membership

from .qa_helpers import M, PASSWORD, PhoneCase, error_code, join, phone_for, web_client

NAMED_PEOPLE_REPORTS = (
    ("apps.reports.views.ARAgingView", "/api/v1/reports/ar-aging/"),
    ("apps.reports.views.APAgingView", "/api/v1/reports/ap-aging/"),
    ("apps.reports.views.TopCustomersView", "/api/v1/reports/top-customers/"),
    ("apps.reports.views.SalesByCustomerView", "/api/v1/reports/sales-by-customer/"),
    ("apps.reports.views.SalesByProductView", "/api/v1/reports/sales-by-product/"),
)


class NamedReportsTest(PhoneCase):
    def test_reports_that_list_named_people_are_refused_for_phones(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        for cls, path in NAMED_PEOPLE_REPORTS:
            self.assertNotIn((cls, "get"), ALLOWLIST, cls)
            res = phone.get(path)
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_endpoint_not_allowed"), path)

    def test_every_report_that_is_still_allowed_returns_only_numbers_and_labels(self):
        """Whatever report stays on the list must not carry customer or supplier names, emails or phones."""
        from apps.customers.models import Customer
        Customer.objects.create(organisation=self.org_a, name="Zed Named Customer", email="zed@example.com",
                                phone="08099999999")
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        for (cls, action), entry in ALLOWLIST.items():
            if not cls.startswith("apps.reports.views."):
                continue
            path = "/api/v1/reports/" + {
                "SalesSummaryView": "sales-summary", "ProfitAndLossView": "profit-and-loss",
                "ExpenseBreakdownView": "expenses", "InventoryValuationView": "inventory-valuation",
                "CashFlowView": "cash-flow", "VATSummaryView": "vat-summary",
            }.get(cls.rsplit(".", 1)[1], "") + "/"
            if path.endswith("//") or path == "/api/v1/reports//":
                continue
            res = phone.get(path)
            self.assertNotIn(b"Zed Named Customer", res.content, cls)
            self.assertNotIn(b"zed@example.com", res.content, cls)
            self.assertNotIn(b"08099999999", res.content, cls)


class LevelEndpointsNeedTheBusinessHeaderTest(PhoneCase):
    def _bare_web(self, user):
        from rest_framework_simplejwt.tokens import RefreshToken
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
        return c

    def test_no_header_is_a_400_and_nothing_changes_even_for_a_two_business_owner(self):
        # owner_a also owns a second business, so "the first business" would be a guess
        second = join(self.org_b, self.owner_a, "owner")
        target = Membership.objects.get(user=self.member_a, organisation=self.org_a)
        c = self._bare_web(self.owner_a)
        listing = c.get(f"{M}/access/")
        self.assertEqual(listing.status_code, 400, listing.content)
        res = c.patch(f"{M}/access/{target.id}/", {"mobile_level": "view", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 400, res.content)
        target.refresh_from_db()
        self.assertEqual(target.mobile_level, "off")
        self.assertEqual(second.mobile_level, "off")

    def test_with_the_header_it_still_works(self):
        target = Membership.objects.get(user=self.member_a, organisation=self.org_a)
        web = web_client(self.owner_a, self.org_a)
        self.assertEqual(web.get(f"{M}/access/").status_code, 200)
        self.assertEqual(web.patch(f"{M}/access/{target.id}/", {"mobile_level": "view", "password": PASSWORD},
                                   format="json").status_code, 200)


class BodyMustBeAnObjectTest(PhoneCase):
    def _post(self, path, payload):
        c = APIClient()
        c.raise_request_exception = False          # a crash must show up as a 500, not as an exception in the test
        return c.post(path, data=json.dumps(payload), content_type="application/json")

    def test_login_mfa_verify_and_refresh_answer_400_to_a_body_that_is_not_an_object(self):
        for path in (f"{M}/auth/login/", f"{M}/auth/mfa/verify/", f"{M}/auth/refresh/"):
            for payload in ([1, 2], ["a"], "text", 5, None, []):
                res = self._post(path, payload)
                self.assertEqual(res.status_code, 400, (path, payload, res.status_code))
