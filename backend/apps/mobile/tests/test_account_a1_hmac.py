"""The emailed reset and deletion codes are stored as HMAC-SHA256 under MOBILE_CODE_HMAC_KEY."""

import hashlib
import hmac
import re
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from apps.authentication.models import PasswordResetOTP
from apps.mobile import codes
from apps.mobile.account_models import AccountDeletionCode

from .build_helpers import BASE, PASSWORD, PHONE_ON, make_org, make_user, phone_for

MAIL = dict(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")


class _U:
    def __init__(self, pk):
        self.pk = pk


class DigestTest(SimpleTestCase):
    def test_it_is_a_real_hmac_sha256_under_the_dedicated_key(self):
        u = _U("11111111-1111-1111-1111-111111111111")
        want = hmac.new(settings.MOBILE_CODE_HMAC_KEY.encode(), f"reset:{u.pk}:123456".encode(),
                        hashlib.sha256).hexdigest()
        self.assertEqual(codes.code_digest("reset", u, "123456"), want)
        self.assertEqual(len(want), 64)

    def test_it_is_not_the_plain_sha256_of_the_code(self):
        u = _U("u1")
        self.assertNotEqual(codes.code_digest("reset", u, "123456"), hashlib.sha256(b"123456").hexdigest())

    def test_purpose_and_person_are_part_of_it(self):
        a, b = _U("a"), _U("b")
        self.assertNotEqual(codes.code_digest("reset", a, "123456"), codes.code_digest("delete", a, "123456"))
        self.assertNotEqual(codes.code_digest("reset", a, "123456"), codes.code_digest("reset", b, "123456"))

    def test_the_web_secret_key_plays_no_part(self):
        u = _U("a")
        before = codes.code_digest("delete", u, "123456")
        with override_settings(SECRET_KEY="a-completely-different-web-secret-key-0123456789abcdef"):
            self.assertEqual(codes.code_digest("delete", u, "123456"), before)

    def test_another_key_gives_another_digest(self):
        u = _U("a")
        before = codes.code_digest("reset", u, "123456")
        with override_settings(MOBILE_CODE_HMAC_KEY="another-dedicated-key-for-the-codes-0123456789"):
            self.assertNotEqual(codes.code_digest("reset", u, "123456"), before)

    def test_a_missing_or_short_key_fails_closed(self):
        for key in ("", "short"):
            with override_settings(MOBILE_CODE_HMAC_KEY=key):
                with self.assertRaises(ImproperlyConfigured):
                    codes.code_digest("reset", _U("a"), "123456")

    def test_comparison_is_constant_time(self):
        u = _U("a")
        digest = codes.code_digest("reset", u, "123456")
        with mock.patch("apps.mobile.codes.hmac.compare_digest", wraps=hmac.compare_digest) as cd:
            self.assertTrue(codes.codes_match(digest, "reset", u, "123456"))
            self.assertFalse(codes.codes_match(digest, "reset", u, "654321"))
            self.assertFalse(codes.codes_match("", "reset", u, "123456"))
        self.assertEqual(cd.call_count, 3)


@override_settings(**PHONE_ON, **MAIL)
class StoredHashTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("ada")
        self.org = make_org("Ada Shop", self.user)

    def test_reset_code_is_stored_keyed_and_still_works(self):
        api = APIClient()
        api.post(f"{BASE}/auth/password-reset/", {"email": self.user.email}, format="json")
        code = re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)
        row = PasswordResetOTP.objects.get(user=self.user, used=False)
        self.assertEqual(row.code_hash, codes.code_digest("reset", self.user, code))
        self.assertNotEqual(row.code_hash, hashlib.sha256(code.encode()).hexdigest())
        r = api.post(f"{BASE}/auth/password-reset/confirm/", {
            "email": self.user.email, "code": code, "new_password": "BrandNewPass123",
            "confirm_password": "BrandNewPass123"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_an_old_unsalted_code_from_before_this_change_is_simply_refused(self):
        PasswordResetOTP.objects.create(user=self.user, code_hash=hashlib.sha256(b"123456").hexdigest())
        r = APIClient().post(f"{BASE}/auth/password-reset/confirm/", {
            "email": self.user.email, "code": "123456", "new_password": "BrandNewPass123",
            "confirm_password": "BrandNewPass123"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_a_reset_code_cannot_pass_as_a_deletion_code(self):
        client, _ = phone_for(self.user, self.org, "full")
        from apps.mobile import account
        row = AccountDeletionCode.objects.create(user=self.user, code_hash=codes.code_digest("reset", self.user, "123456"))
        self.assertFalse(account._check_delete_code(self.user, "123456"))
        row.refresh_from_db()
        self.assertFalse(row.used)

    def test_deletion_code_is_stored_keyed_and_still_works(self):
        client, _ = phone_for(self.user, self.org, "full")
        payload = {"password": PASSWORD, "acknowledge_business_kept": True}
        r = client.post(f"{BASE}/account/delete/", payload, format="json")
        self.assertEqual(r.status_code, 202, r.content)
        code = re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)
        row = AccountDeletionCode.objects.get(user=self.user)
        self.assertEqual(row.code_hash, codes.code_digest("delete", self.user, code))
        self.assertNotEqual(row.code_hash, hashlib.sha256(code.encode()).hexdigest())
        r = client.post(f"{BASE}/account/delete/", {**payload, "email_code": code}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
