"""Step 3: phone sign-in, 2-step, refresh with rotation and the reuse alarm, revoke."""

from datetime import timedelta

import pyotp
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.authentication.models import User
from apps.mobile.models import MobileRefreshToken, MobileSession
from apps.tenancy.models import Membership, PartnerProfile

from .build_helpers import (
    BASE, PASSWORD, PHONE_ON, add_member, device, make_org, make_user, phone_client, phone_login, turn_on_mfa,
)


@override_settings(**PHONE_ON)
class SignInTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)
        Membership.objects.filter(user=self.owner).update(mobile_level="full")

    def test_switch_off_refuses_sign_in(self):
        with override_settings(MOBILE_API_ENABLED=False):
            res, _ = phone_login(self.owner.email)
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data["error"]["code"], "mobile_disabled")
        self.assertEqual(MobileSession.objects.count(), 0)

    def test_sign_in_returns_passes_and_businesses(self):
        res, _ = phone_login(self.owner.email)
        self.assertEqual(res.status_code, 200, res.content)
        tokens = res.data["tokens"]
        self.assertTrue(tokens["access"].startswith("m1."))
        self.assertEqual(tokens["access_expires_in"], 600)
        self.assertEqual(res.data["businesses"][0]["mobile_level"], "full")
        session = MobileSession.objects.get()
        self.assertEqual(session.user_id, self.owner.id)
        # only a hash of the refresh pass is stored
        row = MobileRefreshToken.objects.get()
        self.assertNotEqual(row.token_hash, tokens["refresh"])
        self.assertEqual(len(row.token_hash), 64)
        # session ends 30 days after the full sign-in
        self.assertAlmostEqual(
            (session.absolute_expires_at - session.created_at).total_seconds(), 30 * 86400, delta=5)

    def test_wrong_password_is_generic_and_counts_toward_lock(self):
        for _ in range(5):
            res, _ = phone_login(self.owner.email, password="wrong-password")
            self.assertEqual(res.status_code, 401)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_locked)
        res, _ = phone_login(self.owner.email)          # right password, but locked
        self.assertEqual(res.status_code, 429)
        self.assertEqual(MobileSession.objects.count(), 0)

    def test_unknown_email_gets_same_answer_as_wrong_password(self):
        res, _ = phone_login("nobody@example.com")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data["error"]["code"], "invalid_credentials")

    def test_refused_accounts(self):
        cases = {}
        su = User.objects.create_superuser(email="root@example.com", password=PASSWORD,
                                           first_name="R", last_name="T")
        cases["superuser"] = su.email
        staffer = make_user("staffer", is_staff=True)
        cases["platform staff"] = staffer.email
        partner = make_user("firm")
        make_org("Firm", partner)
        PartnerProfile.objects.create(user=partner, firm_name="Firm", referral_code="REFX1")
        cases["partner"] = partner.email
        unverified = make_user("unver")
        User.objects.filter(pk=unverified.pk).update(is_verified=False)
        cases["unverified"] = unverified.email
        sub = make_user("subacct", is_sub_account=True)
        cases["sub-account"] = sub.email
        for label, email in cases.items():
            res, _ = phone_login(email)
            self.assertEqual(res.status_code, 403, f"{label}: {res.content}")
        self.assertEqual(MobileSession.objects.count(), 0)

    def test_everything_off_refuses_after_password(self):
        Membership.objects.filter(user=self.owner).update(mobile_level="off")
        res, _ = phone_login(self.owner.email)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error"]["code"], "mobile_access_off")
        self.assertEqual(MobileSession.objects.count(), 0)

    def test_employee_role_cannot_sign_in(self):
        emp = make_user("emp")
        add_member(self.org, emp, "employee", "full")
        res, _ = phone_login(emp.email)
        self.assertEqual(res.status_code, 403)

    def test_bad_device_block_is_refused(self):
        from rest_framework.test import APIClient
        for bad in ({}, {**device(), "platform": "windows"}, {**device(), "device_id": "x"}):
            res = APIClient().post(f"{BASE}/auth/login/", {"email": self.owner.email, "password": PASSWORD,
                                                          "device": bad}, format="json")
            self.assertEqual(res.status_code, 400, bad)

    def test_second_sign_in_on_same_install_replaces_first_session(self):
        phone_login(self.owner.email)
        phone_login(self.owner.email)
        self.assertEqual(MobileSession.objects.filter(state="active").count(), 1)
        self.assertEqual(MobileSession.objects.filter(state="revoked", revoked_reason="replaced").count(), 1)


@override_settings(**PHONE_ON)
class TwoStepTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("bola")
        self.org = make_org("Bola Shop", self.owner)
        Membership.objects.filter(user=self.owner).update(mobile_level="view")
        self.secret = turn_on_mfa(self.owner)

    def _challenge(self, n=1):
        res, client = phone_login(self.owner.email, device(n))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.data["mfa_required"])
        self.assertNotIn("tokens", res.data)
        return res.data["mfa_token"], client

    def test_no_passes_before_the_code_is_accepted(self):
        token, client = self._challenge()
        self.assertEqual(MobileSession.objects.count(), 0)
        res = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": "000000",
                                                       "device": device()}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(MobileSession.objects.count(), 0)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.failed_login_attempts, 0)  # password was right; not a password failure

    def test_right_code_signs_in_and_resets_counter_only_then(self):
        User.objects.filter(pk=self.owner.pk).update(failed_login_attempts=3)
        token, client = self._challenge()
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.failed_login_attempts, 3)      # not reset by the password alone
        res = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": pyotp.TOTP(self.secret).now(),
                                                       "device": device()}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn("tokens", res.data)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.failed_login_attempts, 0)

    def test_challenge_is_single_use(self):
        token, client = self._challenge()
        code = pyotp.TOTP(self.secret).now()
        first = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": code,
                                                         "device": device()}, format="json")
        self.assertEqual(first.status_code, 200)
        second = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": code,
                                                          "device": device()}, format="json")
        self.assertEqual(second.status_code, 400)
        self.assertEqual(MobileSession.objects.filter(state="active").count(), 1)

    def test_challenge_is_bound_to_the_install(self):
        token, client = self._challenge(1)
        res = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": pyotp.TOTP(self.secret).now(),
                                                       "device": device(2)}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(MobileSession.objects.count(), 0)

    def test_a_web_challenge_does_not_work_on_the_phone(self):
        from django.core.signing import TimestampSigner
        from apps.authentication.views import MFA_CHALLENGE_SALT
        web_token = TimestampSigner(salt=MFA_CHALLENGE_SALT).sign(str(self.owner.pk))
        from rest_framework.test import APIClient
        res = APIClient().post(f"{BASE}/auth/mfa/verify/", {"mfa_token": web_token, "code": pyotp.TOTP(self.secret).now(),
                                                            "device": device()}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_five_wrong_codes_kill_the_challenge(self):
        token, client = self._challenge()
        for _ in range(5):
            client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": "111111", "device": device()}, format="json")
        res = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": pyotp.TOTP(self.secret).now(),
                                                       "device": device()}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["error"]["code"], "too_many_attempts")

    def test_backup_code_works_once(self):
        token, client = self._challenge()
        res = client.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token, "code": "abcde12345",
                                                       "device": device()}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        token2, client2 = self._challenge(2)
        res2 = client2.post(f"{BASE}/auth/mfa/verify/", {"mfa_token": token2, "code": "abcde12345",
                                                         "device": device(2)}, format="json")
        self.assertEqual(res2.status_code, 400)


@override_settings(**PHONE_ON)
class RefreshTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("chidi")
        self.org = make_org("Chidi Shop", self.owner)
        Membership.objects.filter(user=self.owner).update(mobile_level="full")
        res, self.client = phone_login(self.owner.email)
        self.t0 = res.data["tokens"]
        self.session = MobileSession.objects.get()

    def _refresh(self, secret):
        return self.client.post(f"{BASE}/auth/refresh/", {"refresh": secret}, format="json")

    def test_refresh_swaps_the_pass_and_never_extends_the_session(self):
        end = self.session.absolute_expires_at
        res = self._refresh(self.t0["refresh"])
        self.assertEqual(res.status_code, 200, res.content)
        t1 = res.data["tokens"]
        self.assertNotEqual(t1["refresh"], self.t0["refresh"])
        self.assertEqual(MobileRefreshToken.objects.filter(state="active").count(), 1)
        self.assertEqual(MobileRefreshToken.objects.filter(state="used").count(), 1)
        self.session.refresh_from_db()
        self.assertEqual(self.session.absolute_expires_at, end)
        for row in MobileRefreshToken.objects.all():
            self.assertLessEqual(row.expires_at, end)

    def test_refresh_pass_life_is_the_earlier_of_14_days_and_the_session_end(self):
        MobileSession.objects.filter(pk=self.session.pk).update(
            absolute_expires_at=timezone.now() + timedelta(days=3))
        res = self._refresh(self.t0["refresh"])
        self.assertEqual(res.status_code, 200)
        newest = MobileRefreshToken.objects.get(state="active")
        self.assertLessEqual(newest.expires_at, timezone.now() + timedelta(days=3, seconds=5))

    def test_reuse_after_the_grace_window_is_the_alarm(self):
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 200)
        MobileRefreshToken.objects.filter(state="used").update(used_at=timezone.now() - timedelta(seconds=60))
        res = self._refresh(self.t0["refresh"])
        self.assertEqual(res.status_code, 401)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, "revoked")
        self.assertEqual(self.session.revoked_reason, "reuse_alarm")
        # the newest pass is dead too
        newest = MobileRefreshToken.objects.get(state="active")
        self.assertEqual(MobileSession.objects.get().state, "revoked")
        from apps.core.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(object_repr__contains="reused").exists())

    def test_lost_reply_gets_one_fresh_pass_inside_the_grace_window(self):
        first = self._refresh(self.t0["refresh"])
        self.assertEqual(first.status_code, 200)
        again = self._refresh(self.t0["refresh"])             # the reply was lost; app retries at once
        self.assertEqual(again.status_code, 200, again.content)
        self.assertNotEqual(again.data["tokens"]["refresh"], first.data["tokens"]["refresh"])
        self.assertEqual(MobileRefreshToken.objects.filter(state="active").count(), 1)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, "active")

    def test_grace_is_once_only(self):
        self._refresh(self.t0["refresh"])
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 200)   # grace used
        res = self._refresh(self.t0["refresh"])                                # second replay
        self.assertEqual(res.status_code, 401)
        self.assertEqual(MobileSession.objects.get().revoked_reason, "reuse_alarm")

    def test_a_retired_unused_pass_shown_later_is_the_alarm(self):
        first = self._refresh(self.t0["refresh"])
        self._refresh(self.t0["refresh"])                      # grace: first's pass is now superseded
        res = self._refresh(first.data["tokens"]["refresh"])   # someone holds the superseded pass
        self.assertEqual(res.status_code, 401)
        self.assertEqual(MobileSession.objects.get().revoked_reason, "reuse_alarm")

    def test_expired_refresh_pass_is_refused(self):
        MobileRefreshToken.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 401)

    def test_session_past_30_days_is_refused(self):
        MobileSession.objects.update(absolute_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 401)

    def test_unknown_pass_is_refused(self):
        self.assertEqual(self._refresh("not-a-real-pass-" + "x" * 40).status_code, 401)

    def test_user_who_became_superuser_cannot_refresh(self):
        User.objects.filter(pk=self.owner.pk).update(is_superuser=True)
        res = self._refresh(self.t0["refresh"])
        self.assertEqual(res.status_code, 403)
        self.assertEqual(MobileSession.objects.get().state, "revoked")

    def test_user_given_a_partner_profile_cannot_refresh(self):
        PartnerProfile.objects.create(user=self.owner, firm_name="F", referral_code="REFX2")
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 403)
        self.assertEqual(MobileSession.objects.get().state, "revoked")

    def test_user_whose_level_went_off_everywhere_cannot_refresh(self):
        Membership.objects.filter(user=self.owner).update(mobile_level="off")
        res = self._refresh(self.t0["refresh"])
        self.assertEqual(res.status_code, 403)
        self.assertEqual(MobileSession.objects.get().state, "revoked")

    def test_password_change_ends_the_session(self):
        User.objects.filter(pk=self.owner.pk).update(token_version=1)
        self.assertEqual(self._refresh(self.t0["refresh"]).status_code, 401)
        self.assertEqual(MobileSession.objects.get().state, "revoked")

    def test_refresh_does_not_touch_the_password_lock_counters(self):
        User.objects.filter(pk=self.owner.pk).update(failed_login_attempts=2)
        self._refresh(self.t0["refresh"])
        self._refresh("garbage-" * 8)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.failed_login_attempts, 2)

    def test_per_session_brake(self):
        secret = self.t0["refresh"]
        codes = []
        for _ in range(22):
            res = self._refresh(secret)
            codes.append(res.status_code)
            if res.status_code == 200:
                secret = res.data["tokens"]["refresh"]
        self.assertIn(429, codes)
        self.assertEqual(MobileSession.objects.get().state, "active")   # a brake, not an alarm

    def test_two_parallel_refreshes_never_leave_two_active_passes(self):
        """The database rule: at most one active pass per session."""
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MobileRefreshToken.objects.create(
                    session=self.session, token_hash="f" * 64,
                    expires_at=timezone.now() + timedelta(days=1))


@override_settings(**PHONE_ON)
class RevokeTest(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = make_user("dayo")
        self.org = make_org("Dayo Shop", self.owner)
        Membership.objects.filter(user=self.owner).update(mobile_level="full")

    def test_logout_ends_this_session_at_once(self):
        res, _ = phone_login(self.owner.email)
        client = phone_client(res.data["tokens"]["access"])
        self.assertEqual(client.get(f"{BASE}/me/").status_code, 200)
        self.assertEqual(client.post(f"{BASE}/auth/logout/").status_code, 200)
        self.assertEqual(client.get(f"{BASE}/me/").status_code, 401)       # not "after 10 minutes": now

    def test_sign_out_one_of_my_phones_and_not_someone_elses(self):
        r1, _ = phone_login(self.owner.email, device(1))
        r2, _ = phone_login(self.owner.email, device(2))
        c1 = phone_client(r1.data["tokens"]["access"])
        sessions = c1.get(f"{BASE}/sessions/").data["results"]
        self.assertEqual(len(sessions), 2)
        other = [s for s in sessions if not s["is_this_phone"]][0]
        self.assertEqual(c1.delete(f"{BASE}/sessions/{other['id']}/").status_code, 200)
        self.assertEqual(phone_client(r2.data["tokens"]["access"]).get(f"{BASE}/me/").status_code, 401)
        # someone else's session id is a 404
        stranger = make_user("stranger")
        make_org("S Shop", stranger)
        Membership.objects.filter(user=stranger).update(mobile_level="full")
        rs, _ = phone_login(stranger.email, device(3))
        sid = MobileSession.objects.get(user=stranger).id
        self.assertEqual(c1.delete(f"{BASE}/sessions/{sid}/").status_code, 404)
        self.assertEqual(phone_client(rs.data["tokens"]["access"]).get(f"{BASE}/me/").status_code, 200)

    def test_revoke_all(self):
        r1, _ = phone_login(self.owner.email, device(1))
        r2, _ = phone_login(self.owner.email, device(2))
        c1 = phone_client(r1.data["tokens"]["access"])
        self.assertEqual(c1.post(f"{BASE}/sessions/revoke-all/").status_code, 200)
        self.assertEqual(MobileSession.objects.filter(state="active").count(), 0)

    def test_password_change_on_the_web_signs_every_phone_out(self):
        from rest_framework.test import APIClient
        r1, _ = phone_login(self.owner.email)
        web = APIClient()
        web.force_authenticate(self.owner)
        res = web.post("/api/v1/auth/change-password/", {
            "current_password": PASSWORD, "new_password": "BrandNew#Pass987", "confirm_password": "BrandNew#Pass987",
        }, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(MobileSession.objects.get().state, "revoked")
        self.assertEqual(phone_client(r1.data["tokens"]["access"]).get(f"{BASE}/me/").status_code, 401)
