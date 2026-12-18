"""QA helpers for the phone server tests. Written by QA, independent of the backend's own build_helpers.

Everything here goes through the REAL sign-in endpoint and the REAL gate. Nothing builds a pass by
hand except where a test is about a forged or foreign pass.
"""

import uuid

import pyotp
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.tenancy.models import Membership
from apps.tenancy.services import OrganisationService

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
PHONE_ON = dict(MOBILE_API_ENABLED=True, CACHES=LOCMEM)
PASSWORD = "QaPass#12345"
M = "/api/v1/mobile"
CUSTOMERS = "/api/v1/customers/"
PRODUCTS = "/api/v1/inventory/products/"
EXPENSES = "/api/v1/expenses/"
INVOICES = "/api/v1/sales/invoices/"


def make_user(name, **extra):
    return User.objects.create_user(
        email=f"{name}-{uuid.uuid4().hex[:6]}@qa.example.com", password=PASSWORD,
        first_name=name, last_name="Qa", is_verified=True, **extra,
    )


def make_org(name, owner):
    return OrganisationService.create_organisation(
        name=name, owner=owner, extra={"currency": "NGN", "country": "NG"},
    )


def join(org, user, role, level="off"):
    return Membership.objects.create(organisation=org, user=user, role=role, is_active=True, mobile_level=level)


def device(n=1, platform="android"):
    return {"device_id": f"qa-install-{n:04d}", "name": f"QA Phone {n}", "platform": platform, "app_version": "1.0.0"}


def error_code(res):
    data = getattr(res, "data", None)
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return err.get("code")
    return None


def web_client(user, org):
    """A normal desktop client: Bearer JWT plus the business header."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}",
                       HTTP_X_ORGANISATION_ID=str(org.id))
    return client


def phone_client(access, org_id=None, **extra_headers):
    client = APIClient()
    creds = {"HTTP_AUTHORIZATION": f"Mobile {access}"}
    if org_id is not None:
        creds["HTTP_X_ORGANISATION_ID"] = str(org_id)
    creds.update(extra_headers)
    client.credentials(**creds)
    return client


def sign_in(user, n=1, password=PASSWORD):
    """Real phone sign-in. Returns the response."""
    return APIClient().post(f"{M}/auth/login/", {"email": user.email, "password": password, "device": device(n)},
                            format="json")


def phone_for(user, org, level="full", n=1):
    """Set the person's level in the business, sign in on the phone, return (client, tokens)."""
    Membership.objects.filter(user=user, organisation=org).update(mobile_level=level)
    res = sign_in(user, n)
    assert res.status_code == 200, (res.status_code, res.content[:300])
    return phone_client(res.data["tokens"]["access"], org.id), res.data["tokens"]


def refresh_call(refresh_secret):
    return APIClient().post(f"{M}/auth/refresh/", {"refresh": refresh_secret}, format="json")


def turn_on_mfa(user, backup="qabackup01"):
    secret = pyotp.random_base32()
    user.mfa_enabled = True
    user.mfa_secret = secret
    user.mfa_backup_codes = []
    user.save(update_fields=["mfa_enabled", "mfa_secret", "mfa_backup_codes"])
    return secret


@override_settings(**PHONE_ON)
class PhoneCase(TestCase):
    """Two separate businesses, each with an owner, an admin and a plain member.

    org_a: owner_a, admin_a, member_a      org_b: owner_b (and a customer, product and expense of its own)
    Levels all start Off (the real default). Each test turns on what it needs.
    """

    def setUp(self):
        cache.clear()
        self.owner_a = make_user("ownera")
        self.org_a = make_org("QA Shop A", self.owner_a)
        self.admin_a = make_user("admina")
        self.member_a = make_user("membera")
        join(self.org_a, self.admin_a, "admin")
        join(self.org_a, self.member_a, "manager" if _role_exists("manager") else "accountant")
        self.owner_b = make_user("ownerb")
        self.org_b = make_org("QA Shop B", self.owner_b)

    def full_phone(self, user=None, org=None, level="full", n=1):
        return phone_for(user or self.owner_a, org or self.org_a, level, n)


def _role_exists(role):
    return role in dict(Membership._meta.get_field("role").choices)


def put_on_plan(org, slug):
    """Put a business on the plan with this slug (making the plan row if the test database has none)."""
    from apps.subscriptions.models import Plan, Subscription
    plan, _ = Plan.objects.get_or_create(slug=slug, defaults={"name": f"QA {slug}", "price": 0})
    org.refresh_from_db()
    sub = org.subscription
    if sub is None:
        sub = Subscription.objects.create(plan=plan, status="active")
        org.subscription = sub
        org.save(update_fields=["subscription"])
        return sub
    sub.plan = plan
    sub.save()
    return sub
