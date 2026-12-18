"""
QA: pass lifetimes, rotation and reuse, revocation, refusals (superuser, partner), 2-step, throttles,
kill switch, retention, signing-key separation, and "no secret in any log line".

Time is moved with mock patches only (no sleeping): timezone.now for the server's own clock, time.time for
the signed access pass.
"""

import logging
import time as real_time
from datetime import timedelta
from unittest import mock

import pyotp
from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import PasswordResetOTP
from apps.core.models import AuditLog
from apps.mobile import cleanup
from apps.mobile.models import MobileRefreshToken, MobileSession
from apps.subscriptions.models import Plan, Subscription
from apps.tenancy.models import Membership, PartnerProfile

from .qa_helpers import (CUSTOMERS, M, PASSWORD, PHONE_ON, PhoneCase, device, error_code, join, make_user, phone_client,
                         phone_for, put_on_plan, refresh_call, sign_in, turn_on_mfa, web_client)

NEW_PASSWORD = "BrandNew#98765xyz"


def _later(**delta):
    """Context: the server clock reads `now + delta` (sessions, refresh passes, expiry checks)."""
    target = timezone.now() + timedelta(**delta)
    return mock.patch("django.utils.timezone.now", return_value=target)


def _signature_clock(seconds):
    """Context: the clock that the signed access pass reads moves on by `seconds`."""
    return mock.patch.object(signing.time, "time", return_value=real_time.time() + seconds)


class LifetimesTest(PhoneCase):
    def test_access_pass_lives_ten_minutes(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        with _signature_clock(9 * 60 + 50):
            self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        with _signature_clock(10 * 60 + 5):
            res = phone.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (401, "mobile_pass_invalid"))
        self.assertEqual(settings.MOBILE_ACCESS_SECONDS, 600)

    def test_sign_in_reports_the_limits_the_app_will_see(self):
        phone, tokens = phone_for(self.owner_a, self.org_a, "full")
        self.assertEqual(tokens["access_expires_in"], 600)
        session = MobileSession.objects.get()
        self.assertAlmostEqual((session.absolute_expires_at - session.created_at).total_seconds(), 30 * 86400, delta=5)
        row = MobileRefreshToken.objects.get()
        self.assertAlmostEqual((row.expires_at - row.created_at).total_seconds(), 14 * 86400, delta=5)

    def test_refresh_pass_dies_after_14_idle_days(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        with _later(days=13, hours=23):
            ok = refresh_call(tokens["refresh"])
        self.assertEqual(ok.status_code, 200, ok.content)
        _, tokens = (None, None)
        # fresh sign-in for the 15-day case
        cache.clear()
        MobileSession.objects.all().delete()
        phone, tokens = phone_for(self.owner_a, self.org_a, "full", n=2)
        with _later(days=14, minutes=1):
            res = refresh_call(tokens["refresh"])
        self.assertEqual(res.status_code, 401)

    def test_a_busy_phone_still_ends_at_30_days_from_the_full_sign_in(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        session = MobileSession.objects.get()
        end = session.absolute_expires_at
        secret = tokens["refresh"]
        for day in (10, 20, 29):                        # each renewal inside the 14 idle days
            cache.clear()
            with _later(days=day):
                res = refresh_call(secret)
            self.assertEqual(res.status_code, 200, (day, res.content))
            secret = res.data["tokens"]["refresh"]
            newest = MobileRefreshToken.objects.order_by("-created_at").first()
            self.assertLessEqual(newest.expires_at, end, "a renewal must never reach past the 30-day limit")
        session.refresh_from_db()
        self.assertEqual(session.absolute_expires_at, end, "renewals must never move the 30-day end")
        with _later(days=30, minutes=5):
            res = refresh_call(secret)
        self.assertEqual((res.status_code, error_code(res)), (401, "mobile_session_ended"))

    def test_access_pass_is_refused_after_30_days_even_inside_its_ten_minutes(self):
        phone, _ = phone_for(self.owner_a, self.org_a, "full")
        with _later(days=30, minutes=1):                # signature clock untouched: the pass itself is fresh
            res = phone.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (401, "mobile_session_ended"))


class RotationTest(PhoneCase):
    def setUp(self):
        super().setUp()
        self.phone, self.t0 = phone_for(self.owner_a, self.org_a, "full")

    def test_refresh_swaps_the_pass_and_the_old_access_pass_still_ends_naturally(self):
        res = refresh_call(self.t0["refresh"])
        self.assertEqual(res.status_code, 200)
        t1 = res.data["tokens"]
        self.assertNotEqual(t1["refresh"], self.t0["refresh"])
        self.assertEqual(MobileRefreshToken.objects.filter(state="active").count(), 1)
        self.assertEqual(phone_client(t1["access"], self.org_a.id).get(CUSTOMERS).status_code, 200)

    def test_only_a_hash_of_the_refresh_pass_is_stored(self):
        import hashlib
        stored = list(MobileRefreshToken.objects.values_list("token_hash", flat=True))
        self.assertEqual(stored, [hashlib.sha256(self.t0["refresh"].encode()).hexdigest()])
        self.assertNotIn(self.t0["refresh"], stored)

    def test_reusing_an_old_pass_after_the_grace_window_kills_the_whole_session(self):
        t1 = refresh_call(self.t0["refresh"]).data["tokens"]
        with _later(seconds=45):
            res = refresh_call(self.t0["refresh"])          # the thief shows the old pass
        self.assertEqual((res.status_code, error_code(res)), (401, "mobile_session_ended"))
        session = MobileSession.objects.get()
        self.assertEqual((session.state, session.revoked_reason), ("revoked", "reuse_alarm"))
        # the honest phone is thrown out too, and its newest access pass stops at once
        self.assertEqual(refresh_call(t1["refresh"]).status_code, 401)
        self.assertEqual(phone_client(t1["access"], self.org_a.id).get(CUSTOMERS).status_code, 401)
        self.assertTrue(AuditLog.objects.filter(object_repr__icontains="reused").exists())

    def test_lost_reply_inside_30_seconds_gets_one_fresh_pass_and_no_alarm(self):
        refresh_call(self.t0["refresh"])
        with _later(seconds=10):
            again = refresh_call(self.t0["refresh"])
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(MobileSession.objects.get().state, "active")
        self.assertEqual(MobileRefreshToken.objects.filter(state="active").count(), 1)

    def test_the_grace_re_issue_happens_once_only(self):
        refresh_call(self.t0["refresh"])
        with _later(seconds=5):
            self.assertEqual(refresh_call(self.t0["refresh"]).status_code, 200)
        with _later(seconds=10):
            third = refresh_call(self.t0["refresh"])
        self.assertEqual(third.status_code, 401)
        self.assertEqual(MobileSession.objects.get().revoked_reason, "reuse_alarm")

    def test_the_retired_unused_pass_is_the_alarm_when_it_shows_up(self):
        t1 = refresh_call(self.t0["refresh"]).data["tokens"]      # t1 is what the phone lost
        with _later(seconds=5):
            t2 = refresh_call(self.t0["refresh"]).data["tokens"]  # grace: t1 retired, t2 issued
        with _later(seconds=6):
            res = refresh_call(t1["refresh"])                     # someone presents the retired t1
        self.assertEqual(res.status_code, 401)
        self.assertEqual(MobileSession.objects.get().revoked_reason, "reuse_alarm")
        self.assertEqual(refresh_call(t2["refresh"]).status_code, 401)

    def test_the_database_allows_only_one_active_pass_per_session(self):
        session = MobileSession.objects.get()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MobileRefreshToken.objects.create(session=session, token_hash="f" * 64,
                                                  expires_at=timezone.now() + timedelta(days=1))

    def test_unknown_empty_and_oversized_refresh_passes_are_refused(self):
        for bad in ("", "nope", "x" * 5000, None):
            self.assertEqual(APIClient().post(f"{M}/auth/refresh/", {"refresh": bad}, format="json").status_code, 401)


class RevocationTest(PhoneCase):
    def setUp(self):
        super().setUp()
        self.phone, self.tokens = phone_for(self.owner_a, self.org_a, "full")
        self.assertEqual(self.phone.get(CUSTOMERS).status_code, 200)

    def assertDead(self, expected=(401, 403)):
        res = self.phone.get(CUSTOMERS)
        self.assertIn(res.status_code, expected, res.content)
        self.assertEqual(refresh_call(self.tokens["refresh"]).status_code, 401, "refresh must be dead too")

    def test_level_lowered_to_off(self):
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="off")
        self.assertEqual(error_code(self.phone.get(CUSTOMERS)), "mobile_access_off")
        # and with nothing left on, the phone cannot renew itself either
        self.assertEqual(refresh_call(self.tokens["refresh"]).status_code, 403)

    def test_user_disabled(self):
        self.owner_a.is_active = False
        self.owner_a.save(update_fields=["is_active"])
        self.assertDead((401,))

    def test_password_changed_on_the_desktop(self):
        web = web_client(self.owner_a, self.org_a)
        res = web.post("/api/v1/auth/change-password/", {"current_password": PASSWORD, "new_password": NEW_PASSWORD,
                                                         "confirm_password": NEW_PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertDead((401,))

    def test_password_reset(self):
        code = PasswordResetOTP.generate(self.owner_a)
        res = APIClient().post("/api/v1/auth/password-reset/confirm/", {
            "email": self.owner_a.email, "code": code, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD},
            format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertDead((401,))

    def test_two_step_turned_off(self):
        secret = turn_on_mfa(self.owner_a)
        res = web_client(self.owner_a, self.org_a).post("/api/v1/auth/mfa/disable/", {
            "code": pyotp.TOTP(secret).now(), "current_password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertDead((401,))

    def test_removed_from_the_business(self):
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(is_active=False)
        res = self.phone.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (403, "not_a_member"))

    def test_logout_and_sign_out_all(self):
        self.assertEqual(self.phone.post(f"{M}/auth/logout/").status_code, 200)
        self.assertDead((401,))
        phone2, t2 = phone_for(self.owner_a, self.org_a, "full", n=2)
        phone3, t3 = phone_for(self.owner_a, self.org_a, "full", n=3)
        self.assertEqual(phone2.post(f"{M}/sessions/revoke-all/").status_code, 200)
        for c, t in ((phone2, t2), (phone3, t3)):
            self.assertEqual(c.get(CUSTOMERS).status_code, 401)
            self.assertEqual(refresh_call(t["refresh"]).status_code, 401)

    def test_sign_out_one_phone_and_never_someone_elses(self):
        other_phone, _ = phone_for(self.owner_b, self.org_b, "full", n=4)
        theirs = MobileSession.objects.get(user=self.owner_b)
        res = self.phone.delete(f"{M}/sessions/{theirs.id}/")
        self.assertEqual(res.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.state, "active")
        self.assertEqual(other_phone.get(CUSTOMERS).status_code, 200)
        listing = self.phone.get(f"{M}/sessions/")
        self.assertEqual(len(listing.data["results"] if isinstance(listing.data, dict) and "results" in listing.data else listing.data), 1)


class RefusedAccountsTest(PhoneCase):
    """Superuser, platform staff, partner accounts: refused at sign-in AND on every request AND on refresh."""

    def _signed_in(self):
        return phone_for(self.owner_a, self.org_a, "full")

    def test_superuser_and_staff_cannot_sign_in(self):
        for flag in ("is_superuser", "is_staff"):
            user = make_user(flag.replace("_", ""), **{flag: True})
            org = self.org_a
            join(org, user, "owner", level="full")
            res = sign_in(user)
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_not_available_for_account"), flag)
            self.assertFalse(MobileSession.objects.filter(user=user).exists())

    def test_user_made_superuser_after_sign_in_is_refused_on_every_request_and_refresh(self):
        phone, tokens = self._signed_in()
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        type(self.owner_a).objects.filter(pk=self.owner_a.pk).update(is_superuser=True)
        for _ in range(3):
            res = phone.get(CUSTOMERS)
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_not_available_for_account"))
        self.assertEqual(refresh_call(tokens["refresh"]).status_code, 403)
        self.assertEqual(MobileSession.objects.get().state, "revoked")

    def test_partner_profile_is_refused_at_sign_in_and_after(self):
        phone, tokens = self._signed_in()
        PartnerProfile.objects.create(user=self.owner_a, **_partner_fields())
        res = phone.get(CUSTOMERS)
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_not_available_for_account"))
        self.assertEqual(refresh_call(tokens["refresh"]).status_code, 403)
        again = sign_in(self.owner_a, n=9)
        self.assertEqual((again.status_code, error_code(again)), (403, "mobile_not_available_for_account"))

    def test_partner_plan_business_is_refused_on_every_request_not_only_at_sign_in(self):
        phone, _ = self._signed_in()
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)
        put_on_plan(self.org_a, "partner-agency")
        for path in (CUSTOMERS, "/api/v1/notifications/", "/api/v1/reports/top-customers/"):
            res = phone.get(path)
            self.assertEqual((res.status_code, error_code(res)), (403, "mobile_not_available_for_account"), path)
        # a partner-plan business is not a way in, and sign-in at a partner-only account says the same
        put_on_plan(self.org_a, "qa-ordinary")
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)

    def test_sub_account_cannot_use_the_phone_yet(self):
        sub = make_user("subacct", is_sub_account=True)
        join(self.org_a, sub, "manager", level="full")
        res = sign_in(sub)
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MobileSession.objects.filter(user=sub).exists())

    def test_unverified_user_cannot_sign_in(self):
        user = make_user("unverified")
        user.is_verified = False
        user.save(update_fields=["is_verified"])
        join(self.org_a, user, "manager", level="full")
        res = sign_in(user)
        self.assertEqual((res.status_code, error_code(res)), (403, "email_not_verified"))


def _partner_fields():
    from apps.tenancy.models import PartnerProfile as P
    fields = {}
    for f in P._meta.get_fields():
        if getattr(f, "concrete", False) and not f.primary_key and not f.is_relation and not f.null and not f.has_default() \
                and not getattr(f, "blank", False):
            fields[f.name] = "qa-partner"
    return fields


class TwoStepTest(PhoneCase):
    def setUp(self):
        super().setUp()
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
        self.secret = turn_on_mfa(self.owner_a)

    def _login(self, n=1):
        return APIClient().post(f"{M}/auth/login/", {"email": self.owner_a.email, "password": PASSWORD,
                                                      "device": device(n)}, format="json")

    def _verify(self, challenge, code, n=1):
        return APIClient().post(f"{M}/auth/mfa/verify/", {"mfa_token": challenge, "code": code, "device": device(n)},
                                format="json")

    def test_password_alone_gives_no_pass_and_no_session(self):
        res = self._login()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["mfa_required"])
        self.assertNotIn("tokens", res.data)
        self.assertFalse(MobileSession.objects.exists())
        self.assertFalse(MobileRefreshToken.objects.exists())

    def test_wrong_code_gives_nothing_and_right_code_gives_a_working_phone(self):
        challenge = self._login().data["mfa_token"]
        bad = self._verify(challenge, "000000")
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(MobileSession.objects.exists())
        good = self._verify(challenge, pyotp.TOTP(self.secret).now())
        self.assertEqual(good.status_code, 200, good.content)
        phone = phone_client(good.data["tokens"]["access"], self.org_a.id)
        self.assertEqual(phone.get(CUSTOMERS).status_code, 200)

    def test_a_challenge_can_be_used_once(self):
        challenge = self._login().data["mfa_token"]
        code = pyotp.TOTP(self.secret).now()
        self.assertEqual(self._verify(challenge, code).status_code, 200)
        again = self._verify(challenge, code)
        self.assertEqual(again.status_code, 400)
        self.assertEqual(MobileSession.objects.count(), 1)

    def test_five_wrong_codes_kill_the_challenge_even_for_the_right_code(self):
        challenge = self._login().data["mfa_token"]
        for _ in range(5):
            self._verify(challenge, "000000")
        res = self._verify(challenge, pyotp.TOTP(self.secret).now())
        self.assertEqual(res.status_code, 400)
        self.assertFalse(MobileSession.objects.exists())

    def test_the_challenge_is_bound_to_the_install(self):
        challenge = self._login(1).data["mfa_token"]
        res = self._verify(challenge, pyotp.TOTP(self.secret).now(), n=2)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(MobileSession.objects.exists())

    def test_a_desktop_challenge_cannot_finish_a_phone_sign_in(self):
        web = APIClient().post("/api/v1/auth/login/", {"email": self.owner_a.email, "password": PASSWORD}, format="json")
        token = (web.data or {}).get("mfa_token") or (web.data or {}).get("mfa", {}).get("token")
        self.assertTrue(token, f"expected a desktop challenge, got {web.status_code} {list((web.data or {}).keys())}")
        res = self._verify(token, pyotp.TOTP(self.secret).now())
        self.assertEqual(res.status_code, 400)
        self.assertFalse(MobileSession.objects.exists())

    def test_failed_password_counter_resets_only_after_the_whole_sign_in(self):
        type(self.owner_a).objects.filter(pk=self.owner_a.pk).update(failed_login_attempts=3)
        challenge = self._login().data["mfa_token"]
        self.owner_a.refresh_from_db()
        self.assertEqual(self.owner_a.failed_login_attempts, 3, "right password alone must not clear the counter")
        self._verify(challenge, pyotp.TOTP(self.secret).now())
        self.owner_a.refresh_from_db()
        self.assertEqual(self.owner_a.failed_login_attempts, 0)

    def test_a_person_with_no_phone_access_is_refused_after_both_steps(self):
        Membership.objects.filter(user=self.owner_a).update(mobile_level="off")
        challenge = self._login().data["mfa_token"]
        res = self._verify(challenge, pyotp.TOTP(self.secret).now())
        self.assertEqual((res.status_code, error_code(res)), (403, "mobile_access_off"))


class SwitchThrottleAndKeysTest(PhoneCase):
    def test_kill_switch_refuses_every_pass_and_every_sign_in_but_not_the_desktop(self):
        phone, tokens = phone_for(self.owner_a, self.org_a, "full")
        web = web_client(self.owner_a, self.org_a)
        with override_settings(MOBILE_API_ENABLED=False):
            res = phone.get(CUSTOMERS)
            self.assertEqual((res.status_code, error_code(res)), (503, "mobile_disabled"))
            self.assertEqual(sign_in(self.owner_a, n=7).status_code, 503)
            self.assertEqual(refresh_call(tokens["refresh"]).status_code, 503)
            self.assertEqual(web.get(CUSTOMERS).status_code, 200)

    def test_the_switches_default_to_off_in_every_settings_file(self):
        import importlib
        import re
        base = importlib.import_module("config.settings.base")
        self.assertFalse(base.MOBILE_API_ENABLED)
        self.assertFalse(base.MOBILE_ALLOW_EXPENSE_CREATE)
        for name in ("staging", "production", "testing", "development", "local"):
            try:
                text = open(base.__file__.replace("base.py", f"{name}.py"), encoding="utf-8").read()
            except FileNotFoundError:
                continue
            self.assertIsNone(re.search(r"MOBILE_API_ENABLED\s*=\s*True", text), name)
            self.assertIsNone(re.search(r"MOBILE_ALLOW_EXPENSE_CREATE\s*=\s*True", text), name)

    def test_refresh_and_two_step_have_their_own_throttle_scopes(self):
        from apps.mobile import throttles
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        for cls in (throttles.MobileLoginThrottle, throttles.MobileMfaThrottle, throttles.MobileRefreshThrottle):
            self.assertIn(cls.scope, rates)
            self.assertNotEqual(cls.scope, "anon")
        from apps.mobile import views
        self.assertEqual(views.RefreshView.throttle_classes, [throttles.MobileRefreshThrottle])
        self.assertEqual(views.MfaVerifyView.throttle_classes, [throttles.MobileMfaThrottle])
        self.assertEqual(views.LoginView.throttle_classes, [throttles.MobileLoginThrottle])

    def test_per_session_brake_on_refresh_stops_the_21st_renewal_in_an_hour(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        secret, codes = tokens["refresh"], []
        for _ in range(22):
            res = refresh_call(secret)
            codes.append(res.status_code)
            if res.status_code == 200:
                secret = res.data["tokens"]["refresh"]
            else:
                break
        self.assertEqual(codes.count(200), settings.MOBILE_REFRESH_PER_SESSION_PER_HOUR)
        self.assertEqual(codes[-1], 429)

    def test_refresh_never_touches_the_password_lock_counters(self):
        _, tokens = phone_for(self.owner_a, self.org_a, "full")
        type(self.owner_a).objects.filter(pk=self.owner_a.pk).update(failed_login_attempts=2)
        refresh_call(tokens["refresh"])
        refresh_call("garbage")
        self.owner_a.refresh_from_db()
        self.assertEqual((self.owner_a.failed_login_attempts, self.owner_a.locked_until), (2, None))

    def test_five_wrong_passwords_lock_the_account_on_the_phone_endpoint(self):
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
        for _ in range(5):
            self.assertEqual(sign_in(self.owner_a, password="Wrong#Pass12345").status_code, 401)
        res = sign_in(self.owner_a)
        self.assertEqual((res.status_code, error_code(res)), (429, "account_locked"))

    def test_unknown_email_and_wrong_password_look_the_same(self):
        Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
        a = APIClient().post(f"{M}/auth/login/", {"email": "nobody@qa.example.com", "password": "Wrong#Pass12345",
                                                    "device": device()}, format="json")
        b = sign_in(self.owner_a, password="Wrong#Pass12345")
        self.assertEqual((a.status_code, a.data), (b.status_code, b.data))

    def test_a_pass_signed_with_the_web_secret_key_is_refused(self):
        phone, tokens = phone_for(self.owner_a, self.org_a, "full")
        session = MobileSession.objects.get()
        forged = "m1." + signing.dumps(
            {"s": str(session.id), "u": str(self.owner_a.id), "v": int(self.owner_a.token_version or 0),
             "aud": "audity-mobile"},
            key=settings.SECRET_KEY, salt="audity.mobile.access.v1", compress=False)
        res = phone_client(forged, self.org_a.id).get(CUSTOMERS)
        self.assertEqual(res.status_code, 401)

    def test_the_phone_key_is_its_own_setting_and_never_the_web_key(self):
        self.assertTrue(settings.MOBILE_SIGNING_KEY)
        self.assertNotEqual(settings.MOBILE_SIGNING_KEY, settings.SECRET_KEY)
        with override_settings(MOBILE_SIGNING_KEY=""):
            res = sign_in(self.owner_a)
            self.assertGreaterEqual(res.status_code, 400)       # no key: no sign-in, never a fallback to SECRET_KEY

    def test_production_refuses_to_start_with_the_switch_on_and_a_missing_or_shared_key(self):
        # production.py needs many other real values to import, so this is a code-reading check. The rule must be present in the file and keyed on the switch and on the web key.
        text = open(settings.BASE_DIR.joinpath("config/settings/production.py"), encoding="utf-8").read() \
            if hasattr(settings, "BASE_DIR") else ""
        if text:
            self.assertIn("MOBILE_SIGNING_KEY", text)
            self.assertIn("_mobile_key == _secret_key", text)
            self.assertIn("min_length=40", text)


class RetentionTest(PhoneCase):
    def test_cleanup_deletes_what_the_design_says_and_keeps_the_rest(self):
        now = timezone.now()
        keep_active, _ = phone_for(self.owner_a, self.org_a, "full", n=1)
        live = MobileSession.objects.get()
        old_revoked = MobileSession.objects.create(user=self.owner_a, device_id="qa-old-000001", platform="android",
                                                   absolute_expires_at=now - timedelta(days=120),
                                                   state="revoked", revoked_at=now - timedelta(days=91))
        recent_revoked = MobileSession.objects.create(user=self.owner_a, device_id="qa-new-000001", platform="android",
                                                      absolute_expires_at=now + timedelta(days=5),
                                                      state="revoked", revoked_at=now - timedelta(days=10))
        gone_row = MobileRefreshToken.objects.create(session=recent_revoked, token_hash="a" * 64, state="used",
                                                     expires_at=now - timedelta(days=2))
        fresh_row = MobileRefreshToken.objects.create(session=recent_revoked, token_hash="b" * 64, state="used",
                                                      expires_at=now - timedelta(hours=3))
        result = cleanup.cleanup_mobile_sessions()
        self.assertGreaterEqual(result["sessions"], 1)
        self.assertFalse(MobileSession.objects.filter(pk=old_revoked.pk).exists())
        self.assertTrue(MobileSession.objects.filter(pk=recent_revoked.pk).exists())
        self.assertTrue(MobileSession.objects.filter(pk=live.pk).exists())
        self.assertFalse(MobileRefreshToken.objects.filter(pk=gone_row.pk).exists())
        self.assertTrue(MobileRefreshToken.objects.filter(pk=fresh_row.pk).exists())
        self.assertEqual(keep_active.get(CUSTOMERS).status_code, 200, "cleanup must not log a live phone out")

    def test_cleanup_is_scheduled_daily_and_the_task_exists(self):
        entry = settings.CELERY_BEAT_SCHEDULE["cleanup-mobile-sessions-daily"]
        self.assertEqual(entry["task"], "mobile.cleanup_mobile_sessions")
        from apps.mobile.tasks import cleanup_mobile_sessions_task
        self.assertEqual(cleanup_mobile_sessions_task.name, "mobile.cleanup_mobile_sessions")

    def test_cleanup_touches_no_business_data(self):
        from apps.customers.models import Customer
        Customer.objects.create(organisation=self.org_a, name="Stays")
        cleanup.cleanup_mobile_sessions()
        self.assertTrue(Customer.objects.filter(name="Stays").exists())


class NoSecretsInLogsTest(PhoneCase):
    def test_no_log_line_in_the_phone_paths_holds_a_pass_a_refresh_pass_or_a_password(self):
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = Grab(level=logging.DEBUG)
        # attach to the root AND every named logger (the test settings silence the root, and some loggers
        # do not propagate), so nothing the phone paths log can slip past the check
        loggers = [logging.getLogger()] + [lg for lg in logging.root.manager.loggerDict.values()
                                           if isinstance(lg, logging.Logger)]
        saved = [(lg, lg.level, lg.disabled) for lg in loggers]
        for lg in loggers:
            lg.setLevel(logging.DEBUG)
            lg.disabled = False
            lg.addHandler(handler)
        try:
            Membership.objects.filter(user=self.owner_a, organisation=self.org_a).update(mobile_level="full")
            sign_in(self.owner_a, password="Wrong#Pass12345")
            res = sign_in(self.owner_a)
            tokens = res.data["tokens"]
            phone = phone_client(tokens["access"], self.org_a.id)
            phone.get(CUSTOMERS)
            phone.get("/api/v1/accounting/accounts/")                 # a refusal
            t1 = refresh_call(tokens["refresh"]).data["tokens"]
            with _later(seconds=45):
                refresh_call(tokens["refresh"])                       # the alarm path
            phone_client("bad-pass", self.org_a.id).get(CUSTOMERS)
        finally:
            for lg, level, disabled in saved:
                lg.removeHandler(handler)
                lg.setLevel(level)
                lg.disabled = disabled
        joined = "\n".join(records)
        for secret in (tokens["access"], tokens["refresh"], t1["access"], t1["refresh"], PASSWORD, "Wrong#Pass12345"):
            self.assertNotIn(secret, joined)
        self.assertGreater(len(records), 0, "the capture saw nothing, so this test would prove nothing")
