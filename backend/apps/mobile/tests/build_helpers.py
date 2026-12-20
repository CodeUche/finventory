"""Small helpers for the backend engineer's own step tests (QA writes its own files)."""

from apps.authentication.models import User
from apps.tenancy.models import Membership
from apps.tenancy.services import OrganisationService


def make_user(name, **extra):
    return User.objects.create_user(
        email=f"{name}@example.com", password="TestPass123!",
        first_name=name, last_name="T", is_verified=True, **extra,
    )


def make_org(name, owner):
    return OrganisationService.create_organisation(
        name=name, owner=owner, extra={"currency": "NGN", "country": "NG"},
    )


def add_member(org, user, role, level="off", modules="edit"):
    """A team member. Non-owner roles get the desktop module rights too (the phone never widens them)."""
    from apps.tenancy.models import ModulePermission
    m = Membership.objects.create(
        organisation=org, user=user, role=role, is_active=True, mobile_level=level,
    )
    if modules and role not in ("owner", "admin"):
        for module, _label in ModulePermission.MODULE_CHOICES:
            ModulePermission.objects.create(membership=m, module=module, access_level=modules)
    return m


import pyotp
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
PHONE_ON = dict(
    MOBILE_API_ENABLED=True,
    CACHES=LOCMEM,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher", "django.contrib.auth.hashers.PBKDF2PasswordHasher"],
)
PASSWORD = "TestPass123!"
BASE = "/api/v1/mobile"


def device(n=1, platform="android"):
    return {"device_id": f"install-0000000{n}", "name": f"Test Phone {n}", "platform": platform, "app_version": "1.0.0"}


def turn_on_mfa(user):
    from apps.authentication.views import _hash_code
    secret = pyotp.random_base32()
    user.mfa_enabled = True
    user.mfa_secret = secret
    user.mfa_backup_codes = [_hash_code("abcde12345")]
    user.save(update_fields=["mfa_enabled", "mfa_secret", "mfa_backup_codes"])
    return secret


def phone_login(user_email, dev=None, password=PASSWORD):
    """Sign in on a phone. Returns (response, client)."""
    client = APIClient()
    res = client.post(f"{BASE}/auth/login/", {"email": user_email, "password": password,
                                             "device": dev or device()}, format="json")
    return res, client


def phone_client(access, org_id=None):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Mobile {access}",
                       **({"HTTP_X_ORGANISATION_ID": str(org_id)} if org_id else {}))
    return client


def phone_for(user, org, level="full", n=1):
    """A signed-in phone for `user` in `org` at `level`. Returns (client, login_response_data)."""
    from apps.tenancy.models import Membership
    Membership.objects.filter(user=user, organisation=org).update(mobile_level=level)
    res, _ = phone_login(user.email, device(n))
    assert res.status_code == 200, res.content
    return phone_client(res.data["tokens"]["access"], org.id), res.data
