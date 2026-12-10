"""
Partner / reseller screens work across businesses.

Run through the real URLs. On PostgreSQL every request runs as the restricted
role, so row-level security applies; on SQLite the same tests check behaviour.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role
from apps.customers.models import Customer
from apps.inventory.models import Product, Warehouse
from apps.inventory.services import InventoryService
from apps.sales.services import SaleService
from apps.subscriptions.models import Plan, Subscription
from apps.tenancy.models import (
    Invitation, Membership, ModulePermission, PartnerAccessRequest, PartnerClientLink, PartnerProfile,
)
from apps.tenancy.services import OrganisationService
from apps.tenancy.views import _provision_partner_membership

T = "/api/v1/tenancy"


def make_user(name, **extra):
    return User.objects.create_user(
        email=f"{name}@example.com", password="TestPass123!",
        first_name=name, last_name="T", is_verified=True, **extra,
    )


def make_org(name, owner, price=None):
    org = OrganisationService.create_organisation(
        name=name, owner=owner, extra={"currency": "NGN", "country": "NG"},
    )
    if price:
        _set_org(str(org.id))
        warehouse = Warehouse.objects.create(organisation=org, name="W", is_default=True)
        product = Product.objects.create(
            organisation=org, sku=f"S-{name}", name="Widget",
            cost_price=Decimal("1"), selling_price=Decimal(price),
        )
        InventoryService.record_movement(
            organisation=org, product=product, warehouse=warehouse, quantity=Decimal("5"),
            movement_type="opening", unit_cost=Decimal("1"), reference="seed", created_by=owner,
        )
        customer = Customer.objects.create(organisation=org, code="C1", name="Buyer")
        SaleService.create_sale(
            organisation=org, created_by=owner, customer=customer, warehouse=warehouse,
            items=[{"product_id": str(product.id), "quantity": 1, "unit_price": Decimal(price),
                    "tax_rate": Decimal("0")}],
            payment_method="credit",
        )
    _set_org(SENTINEL)
    return org


def member(org, user, role):
    Membership.objects.create(organisation=org, user=user, role=role, is_active=True)


@tag("rls")
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.partner = make_user("firm")
        self.firm = make_org("Firm", self.partner)
        plan = Plan.objects.get(slug="partner-agency")
        sub = Subscription.objects.filter(organisation=self.firm).first()
        if sub is None:
            sub = Subscription.objects.create(plan=plan, status="active")
            self.firm.subscription = sub
            self.firm.save(update_fields=["subscription"])
        sub.plan, sub.status = plan, "active"
        sub.current_period_end = timezone.now() + timedelta(days=30)
        sub.save()
        self.profile = PartnerProfile.objects.create(user=self.partner, firm_name="The Firm", max_clients=10)

        self.owner_a, self.owner_b = make_user("owner-a"), make_user("owner-b")
        self.a = make_org("Client A", self.owner_a, price="1000.00")
        self.b = make_org("Client B", self.owner_b, price="7000.00")

    def link(self, org, role=Membership.Role.ACCOUNTANT):
        _set_org(str(org.id))
        link = PartnerClientLink.objects.create(partner=self.profile, organisation=org)
        _set_org(SENTINEL)
        if role == Membership.Role.ACCOUNTANT:
            _provision_partner_membership(self.partner, org)
        else:
            member(org, self.partner, role)
        return link

    def call(self, method, url, user=None, org=None, data=None):
        client = APIClient()
        client.force_authenticate(user or self.partner)
        headers = {"HTTP_X_ORGANISATION_ID": str((org or self.firm).id)}
        with as_app_role():
            return getattr(client, method)(url, data, format="json", **headers)

    def count(self, model, org, **filters):
        _set_org(str(org.id))
        try:
            return model.objects.filter(organisation=org, **filters).count()
        finally:
            _set_org(SENTINEL)


class AgencyScreens(Base):
    def test_client_list_and_count(self):
        self.link(self.a)
        self.link(self.b)
        res = self.call("get", f"{T}/partner/clients/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual({r["org_name"] for r in res.data}, {"Client A", "Client B"})
        res = self.call("get", f"{T}/partner/profile/")
        self.assertEqual(res.data["active_client_count"], 2)

    def test_add_then_remove_a_client(self):
        member(self.a, self.partner, Membership.Role.ACCOUNTANT)
        res = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, res.data)
        link_id = res.data["id"]
        again = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(again.status_code, 400)
        res = self.call("delete", f"{T}/partner/{link_id}/clients/")
        self.assertEqual(res.status_code, 204, getattr(res, "data", None))
        self.assertEqual(self.count(PartnerClientLink, self.a, is_active=True), 0)
        self.assertFalse(Membership.objects.get(organisation=self.a, user=self.partner).is_active)

    def test_adding_a_client_never_changes_the_role_the_owner_gave(self):
        member(self.a, self.partner, Membership.Role.VIEWER)
        res = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(Membership.objects.get(organisation=self.a, user=self.partner).role, "viewer")
        self.assertEqual(self.count(PartnerClientLink, self.a), 0)

    def _ticks(self, org):
        _set_org(str(org.id))
        try:
            return dict(ModulePermission.objects.filter(
                membership__organisation=org, membership__user=self.partner,
            ).values_list("module", "access_level"))
        finally:
            _set_org(SENTINEL)

    def test_adding_a_client_keeps_the_owners_ticks(self):
        member(self.a, self.partner, Membership.Role.ACCOUNTANT)
        _set_org(str(self.a.id))
        ModulePermission.objects.create(
            membership=Membership.objects.get(organisation=self.a, user=self.partner),
            module="reports", access_level="view",
        )
        _set_org(SENTINEL)
        res = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self._ticks(self.a), {"reports": "view"})

    def test_adding_a_client_invited_without_ticks_gives_the_accountant_set(self):
        member(self.a, self.partner, Membership.Role.ACCOUNTANT)
        res = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, res.data)
        ticks = self._ticks(self.a)
        self.assertEqual((ticks["accounting"], ticks["sales"], ticks["settings"]), ("edit", "view", "none"))

    def test_client_limit_is_enforced(self):
        self.profile.max_clients = 1
        self.profile.save()
        PartnerProfile.objects.filter(pk=self.profile.pk).update(max_clients=1)
        self.link(self.a)
        member(self.b, self.partner, Membership.Role.ACCOUNTANT)
        res = self.call("post", f"{T}/partner/clients/", data={"organisation_id": str(self.b.id)})
        self.assertEqual(res.status_code, 403, res.data)
        self.assertIn("limit", res.data["error"])

    def test_dashboard_totals(self):
        self.link(self.a)
        self.link(self.b)
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual(res.status_code, 200, res.data)
        by_name = {c["org_name"]: c for c in res.data["clients"]}
        self.assertEqual(by_name["Client A"]["outstanding_balance"], 1000.0)
        self.assertEqual(by_name["Client B"]["outstanding_balance"], 7000.0)
        self.assertEqual(res.data["totals"]["total_outstanding"], 8000.0)
        self.assertEqual(res.data["totals"]["total_revenue"], 8000.0)

    def test_dashboard_shows_no_figures_for_a_messaging_only_client(self):
        self.link(self.a)
        self.link(self.b, role=Membership.Role.PARTNER_CONTACT)
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual([c["org_name"] for c in res.data["clients"]], ["Client A"])
        self.assertEqual(res.data["totals"]["total_outstanding"], 1000.0)

    def test_another_partner_sees_none_of_it(self):
        link = self.link(self.a)
        other = make_user("other-firm", is_superuser=True)
        PartnerProfile.objects.create(user=other)
        self.assertEqual(self.call("get", f"{T}/partner/clients/", user=other).data, [])
        self.assertEqual(self.call("delete", f"{T}/partner/{link.id}/clients/", user=other).status_code, 404)

    def test_request_list_and_withdraw_access(self):
        res = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, res.data)
        listed = self.call("get", f"{T}/partner/access-requests/")
        self.assertEqual([r["org_name"] for r in listed.data], ["Client A"])
        res = self.call("delete", f"{T}/partner/{listed.data[0]['id']}/access-requests/")
        self.assertEqual(res.status_code, 204, getattr(res, "data", None))
        self.assertEqual(self.count(PartnerAccessRequest, self.a, status="withdrawn"), 1)

    def _invite(self, profile):
        _set_org(str(self.a.id))
        req = PartnerAccessRequest.objects.create(
            partner=profile, organisation=self.a, requested_by=self.owner_a,
            invite_token=uuid.uuid4(),
        )
        _set_org(SENTINEL)
        return str(req.invite_token)

    def test_accept_an_invite_token(self):
        res = self.call("post", f"{T}/partner/accept-invite/", data={"token": self._invite(self.profile)})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.count(PartnerClientLink, self.a, is_active=True), 1)
        self.assertEqual(Membership.objects.get(organisation=self.a, user=self.partner).role, "accountant")

    def test_an_invite_made_for_another_firm_is_refused(self):
        someone = PartnerProfile.objects.create(user=make_user("someone"))
        token = self._invite(someone)
        res = self.call("post", f"{T}/partner/accept-invite/", data={"token": token})
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("different email address", res.data["error"])
        self.assertEqual(self.count(PartnerAccessRequest, self.a, invite_token_used=False, status="pending"), 1)
        self.assertFalse(Membership.objects.filter(organisation=self.a, user=self.partner).exists())

    def test_partner_invoices(self):
        self.link(self.a)
        body = {"client_org": str(self.a.id), "issue_date": str(date.today()), "due_date": str(date.today()),
                "tax_rate": "0", "items": [{"description": "Retainer", "quantity": 2, "unit_price": "2500.50"}]}
        res = self.call("post", f"{T}/partner-invoices/", data=body)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data["total"]), Decimal("5001.00"))
        pk = res.data["id"]
        self.assertEqual(len(self.call("get", f"{T}/partner-invoices/").data), 1)
        self.assertEqual(self.call("get", f"{T}/partner-invoices/{pk}/").data["client_org_name"], "Client A")
        self.assertEqual(self.call("post", f"{T}/partner-invoices/{pk}/mark_paid/").data["status"], "paid")
        refused = self.call("post", f"{T}/partner-invoices/", data={**body, "client_org": str(self.b.id)})
        self.assertEqual(refused.status_code, 403)

    def test_commission_white_label_and_inbox(self):
        self.link(self.a, role=Membership.Role.PARTNER_CONTACT)
        self.assertEqual(self.call("get", f"{T}/partner/commission/").status_code, 200)
        res = self.call("get", "/api/v1/messaging/partner_inbox/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([r["organisation_name"] for r in res.data["results"]], ["Client A"])

    def test_switching_into_a_client(self):
        self.link(self.a)
        self.link(self.b)
        res = self.call("get", f"{T}/organisations/")
        rows = res.data["results"] if isinstance(res.data, dict) else res.data
        firms = {r["name"]: r["managing_firm_name"] for r in rows}
        self.assertEqual(firms, {"Firm": None, "Client A": "The Firm", "Client B": "The Firm"})
        for org, amount in ((self.a, "1000.00"), (self.b, "7000.00")):
            res = self.call("get", "/api/v1/sales/invoices/", org=org)
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual([Decimal(r["total_amount"]) for r in res.data["results"]], [Decimal(amount)])
            mine = self.call("get", f"{T}/organisations/{org.id}/my_membership/", org=org)
            self.assertEqual(mine.data["partner_firm_name"], "The Firm")


class OwnerSideOfPartnerAccess(Base):
    """The business owner's half, for an owner who has more than one business."""

    def setUp(self):
        super().setUp()
        self.second = make_org("Second Shop", self.owner_a)

    def _both(self, method, path, **kwargs):
        # Whichever business the owner is looking at, it must work.
        return self.call(method, path, user=self.owner_a, **kwargs)

    def test_requests_approve_list_and_revoke(self):
        for org in (self.a, self.second):
            self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(org.id)})
            base = f"{T}/organisations/{org.id}"
            reqs = self._both("get", f"{base}/partner-requests/", org=org)
            self.assertEqual(len(reqs.data), 1, org.name)
            res = self._both("post", f"{base}/partner-requests/{reqs.data[0]['id']}/approve/", org=org)
            self.assertEqual(res.status_code, 200, res.data)
            links = self._both("get", f"{base}/partner-access/", org=org)
            self.assertEqual(len(links.data), 1, org.name)
            res = self._both("delete", f"{base}/partner-access/{links.data[0]['id']}/", org=org)
            self.assertEqual(res.status_code, 204)

    def test_invite_token_generation_and_team_invitations(self):
        for org in (self.a, self.second):
            base = f"{T}/organisations/{org.id}"
            res = self._both("post", f"{base}/generate-partner-invite/", org=org,
                             data={"partner_email": self.partner.email})
            self.assertEqual(res.status_code, 201, res.data)
            res = self._both("post", f"{base}/invite/", org=org,
                             data={"email": f"x{org.slug}@example.com", "role": "staff"})
            self.assertEqual(res.status_code, 201, res.data)
            self.assertEqual(len(self._both("get", f"{base}/invitations/", org=org).data), 1)


class AdminRightsComeFromTheBusinessBeingChanged(Base):
    @patch("apps.tenancy.views._get_max_team_members", return_value=10)
    def test_owner_of_one_business_cannot_administer_another_where_only_a_viewer(self, _seats):
        intruder = make_user("intruder")
        mine = make_org("Intruder Co", intruder)
        member(self.a, intruder, Membership.Role.VIEWER)
        base = f"{T}/organisations/{self.a.id}"
        attempts = [
            ("post", f"{base}/invite/", {"email": "alt@example.com", "role": "admin"}),
            ("post", f"{base}/create_subaccount/", {"username": "alt", "password": "Pass-w0rd-123", "role": "admin"}),
            ("get", f"{base}/invitations/", None),
            ("get", f"{base}/partner-requests/", None),
            ("get", f"{base}/email_config/", None),
            ("post", f"{base}/generate-partner-invite/", {"partner_email": self.partner.email}),
        ]
        for method, url, data in attempts:
            with self.subTest(url=url):
                res = self.call(method, url, user=intruder, org=mine, data=data)
                self.assertEqual(res.status_code, 403, getattr(res, "data", None))
        self.assertEqual(self.count(Invitation, self.a), 0)
        self.assertEqual(Membership.objects.filter(organisation=self.a).count(), 2)


class PlatformStats(Base):
    def test_every_business_is_counted_once(self):
        member(self.a, make_user("second-member"), Membership.Role.STAFF)
        admin = make_user("platform", is_superuser=True)
        res = self.call("get", "/api/v1/platform/stats/", user=admin)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["summary"]["total_invoices"], 2)
        rows = {o["name"]: o for o in res.data["organisations"]}
        self.assertEqual(rows["Client A"]["invoice_count"], 1)
        self.assertEqual(rows["Client A"]["member_count"], 2)
        self.assertEqual(rows["Client B"]["invoice_count"], 1)
        self.assertEqual(
            Decimal(res.data["summary"]["total_revenue"]),
            sum(Decimal(o["total_revenue"]) for o in res.data["organisations"]),
        )

    def test_revenue_is_not_multiplied_by_the_number_of_members(self):
        from apps.sales.models import Invoice
        _set_org(str(self.a.id))
        Invoice.objects.filter(organisation=self.a).update(status="paid")
        _set_org(SENTINEL)
        member(self.a, make_user("second-member"), Membership.Role.STAFF)
        res = self.call("get", "/api/v1/platform/stats/", user=make_user("platform", is_superuser=True))
        rows = {o["name"]: o for o in res.data["organisations"]}
        self.assertEqual(Decimal(rows["Client A"]["total_revenue"]), Decimal("1000.00"))
        self.assertEqual(Decimal(res.data["summary"]["total_revenue"]), Decimal("1000.00"))


class DashboardRespectsSalesAccess(Base):
    """An owner who set an accountant's sales access to none must not leak sales figures."""

    def _set_sales(self, org, level):
        from apps.tenancy.models import ModulePermission
        _set_org(str(org.id))
        try:
            membership = Membership.objects.get(organisation=org, user=self.partner)
            ModulePermission.objects.update_or_create(
                membership=membership, module="sales", defaults={"access_level": level})
        finally:
            _set_org(SENTINEL)

    def test_sales_none_hides_the_figures_and_keeps_them_out_of_the_totals(self):
        self.link(self.a)
        self.link(self.b)
        self._set_sales(self.a, "none")
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual(res.status_code, 200, res.data)
        by_name = {c["org_name"]: c for c in res.data["clients"]}
        a = by_name["Client A"]
        self.assertTrue(a["sales_hidden"])
        self.assertIsNone(a["revenue_this_month"])
        self.assertIsNone(a["outstanding_balance"])
        self.assertIsNone(a["overdue_count"])
        self.assertEqual(by_name["Client B"]["outstanding_balance"], 7000.0)
        self.assertEqual(res.data["totals"]["total_outstanding"], 7000.0)
        self.assertEqual(res.data["totals"]["total_revenue"], 7000.0)
        self.assertEqual(res.data["totals"]["client_count"], 2)

    def test_sales_view_still_shows_the_figures(self):
        self.link(self.a)
        self._set_sales(self.a, "view")
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertFalse(res.data["clients"][0]["sales_hidden"])
        self.assertEqual(res.data["clients"][0]["outstanding_balance"], 1000.0)

    def _tick(self, org, module, level):
        _set_org(str(org.id))
        try:
            ModulePermission.objects.update_or_create(
                membership=Membership.objects.get(organisation=org, user=self.partner),
                module=module, defaults={"access_level": level})
        finally:
            _set_org(SENTINEL)

    def test_customer_and_product_counts_follow_their_own_ticks(self):
        self.link(self.a)
        self.link(self.b)
        self._tick(self.a, "customers", "none")
        self._tick(self.b, "inventory", "none")
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual(res.status_code, 200, res.data)
        by_name = {c["org_name"]: c for c in res.data["clients"]}
        self.assertIsNone(by_name["Client A"]["total_customers"])
        self.assertEqual(by_name["Client A"]["total_products"], 1)
        self.assertEqual(by_name["Client B"]["total_customers"], 1)
        self.assertIsNone(by_name["Client B"]["total_products"])
        self.assertEqual(res.data["totals"]["total_customers"], 1)
        self.assertEqual(res.data["totals"]["total_products"], 1)

    def test_totals_are_blank_when_no_client_shares_the_counts(self):
        self.link(self.a)
        self._tick(self.a, "customers", "none")
        self._tick(self.a, "inventory", "none")
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertIsNone(res.data["totals"]["total_customers"])
        self.assertIsNone(res.data["totals"]["total_products"])

    def test_an_empty_dashboard_still_has_a_client_count(self):
        res = self.call("get", f"{T}/partner/consolidated/")
        self.assertEqual(res.data["clients"], [])
        self.assertEqual(res.data["totals"]["client_count"], 0)
