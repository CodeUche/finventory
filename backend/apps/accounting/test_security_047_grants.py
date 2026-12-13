"""Security round 047: who can unlock a closed year and hand out posting grants."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.accounting.models import FinancialPeriod, FiscalYear
from apps.accounting.tests import _auth_client, _make_org, _make_user, _upgrade_to_business
from apps.tenancy.models import Membership

BASE = "/api/v1/accounting/periods"


class GrantRules(TestCase):
    def setUp(self):
        self.owner = _make_user("g047_owner@example.com")
        self.org = _make_org(self.owner, "G047 Org")
        _upgrade_to_business(self.org)
        self.admin = _make_user("g047_admin@example.com")
        Membership.objects.create(user=self.admin, organisation=self.org, role="admin", is_active=True)
        self.staff = _make_user("g047_staff@example.com")
        Membership.objects.create(user=self.staff, organisation=self.org, role="staff", is_active=True)
        self.gone = _make_user("g047_gone@example.com")
        Membership.objects.create(user=self.gone, organisation=self.org, role="staff", is_active=False)
        self.outsider = _make_user("g047_out@example.com")
        self.owner_api = _auth_client(self.owner, self.org)
        self.admin_api = _auth_client(self.admin, self.org)
        self.period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=8, is_locked=True)

    def grant(self, api, user, **body):
        return api.post(f"{BASE}/{self.period.id}/grants/", {"user_id": str(user.id), **body}, format="json")

    def test_admin_can_grant_a_member_up_to_7_days(self):
        self.assertEqual(self.grant(self.admin_api, self.staff, days=7).status_code, 201)

    def test_admin_cannot_grant_more_than_7_days_but_owner_can(self):
        self.assertEqual(self.grant(self.admin_api, self.staff, days=8).status_code, 403)
        self.assertEqual(self.grant(self.owner_api, self.staff, days=30).status_code, 201)

    def test_long_expires_at_is_owner_only_and_capped_at_30_days(self):
        far = (timezone.now() + timedelta(days=20)).isoformat()
        self.assertEqual(self.grant(self.admin_api, self.staff, expires_at=far).status_code, 403)
        self.assertEqual(self.grant(self.owner_api, self.staff, expires_at=far).status_code, 201)
        too_far = (timezone.now() + timedelta(days=40)).isoformat()
        self.assertEqual(self.grant(self.owner_api, self.staff, expires_at=too_far).status_code, 400)

    def test_bad_days_and_dates_are_400_not_500(self):
        for bad in ("abc", 0, -2, 31, 2.5, [1], {"a": 1}, True):
            res = self.grant(self.owner_api, self.staff, days=bad)
            self.assertEqual(res.status_code, 400, (bad, res.data))
        for bad in ("not a date", 12345, ["x"], "2020-01-01T00:00:00Z"):
            res = self.grant(self.owner_api, self.staff, expires_at=bad)
            self.assertEqual(res.status_code, 400, (bad, res.data))

    def test_grantee_must_be_an_active_member_of_this_business(self):
        for person in (self.outsider, self.gone):
            self.assertEqual(self.grant(self.owner_api, person).status_code, 400)
        res = self.owner_api.post(f"{BASE}/{self.period.id}/grants/", {"user_id": "nonsense"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_admin_cannot_grant_themselves_but_owner_can(self):
        res = self.grant(self.admin_api, self.admin)
        self.assertEqual(res.status_code, 403)
        self.assertIn("owner", res.data["error"].lower())
        self.assertEqual(self.grant(self.owner_api, self.owner).status_code, 201)


class UnlockClosedYear(TestCase):
    def setUp(self):
        self.owner = _make_user("u047_owner@example.com")
        self.org = _make_org(self.owner, "U047 Org")
        _upgrade_to_business(self.org)
        self.admin = _make_user("u047_admin@example.com")
        Membership.objects.create(user=self.admin, organisation=self.org, role="admin", is_active=True)
        fy = FiscalYear.objects.create(organisation=self.org, year=2024, start_date="2024-01-01",
                                       end_date="2024-12-31", is_closed=True)
        self.closed = FinancialPeriod.objects.create(organisation=self.org, year=2024, month=3,
                                                     is_locked=True, fiscal_year=fy)
        self.open_one = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=3, is_locked=True)

    def unlock(self, user, period):
        return _auth_client(user, self.org).post(f"{BASE}/{period.id}/unlock/", {"reason": "fix"}, format="json")

    def test_admin_cannot_unlock_a_period_in_a_closed_year(self):
        res = self.unlock(self.admin, self.closed)
        self.assertEqual(res.status_code, 403)
        self.closed.refresh_from_db()
        self.assertTrue(self.closed.is_locked)

    def test_owner_can_unlock_a_period_in_a_closed_year(self):
        self.assertEqual(self.unlock(self.owner, self.closed).status_code, 200)

    def test_admin_can_still_unlock_an_ordinary_period(self):
        self.assertEqual(self.unlock(self.admin, self.open_one).status_code, 200)

    def test_year_end_close_uses_the_validated_business_not_the_raw_header(self):
        other_owner = _make_user("u047_other@example.com")
        other_org = _make_org(other_owner, "Other 047")
        _upgrade_to_business(other_org)
        api = _auth_client(self.admin, self.org)
        api.credentials(HTTP_AUTHORIZATION=api._credentials["HTTP_AUTHORIZATION"],
                        HTTP_X_ORGANISATION_ID=str(other_org.id))
        res = api.post("/api/v1/accounting/year-end-close/", {"fiscal_year": 2024}, format="json")
        self.assertIn(res.status_code, (400, 403, 404))
