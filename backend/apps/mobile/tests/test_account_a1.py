"""Phone account extras: reset by emailed code, delete my account, plan status."""

import json
import re
from datetime import timedelta
from decimal import Decimal

import pyotp
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.mobile import account
from apps.mobile.account_models import AccountDeletionRequest
from apps.mobile.models import MobileSession
from apps.tenancy.models import Membership

from .build_helpers import (BASE, PASSWORD, PHONE_ON, add_member, device, make_org, make_user, phone_for,
                            phone_client, phone_login, turn_on_mfa)

RESET = f"{BASE}/auth/password-reset/"
CONFIRM = f"{BASE}/auth/password-reset/confirm/"
DELETE = f"{BASE}/account/delete/"
PLAN = f"{BASE}/plan/"
MAIL = dict(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")


def body(res):
    return json.loads(res.content or b"null")


def code(res):
    b = body(res)
    return b["error"]["code"] if isinstance(b, dict) and isinstance(b.get("error"), dict) else None


def sent_code():
    return re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)


@override_settings(**PHONE_ON, **MAIL)
class ResetByCodeTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("ada")
        self.org = make_org("Ada Shop", self.user)
        self.api = APIClient()

    def confirm(self, c, pw="BrandNewPass123", **kw):
        return self.api.post(CONFIRM, {"email": self.user.email, "code": c, "new_password": pw,
                                       "confirm_password": pw, **kw}, format="json")

    def test_code_is_emailed_and_resets_the_password(self):
        r = self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        r = self.confirm(sent_code())
        self.assertEqual(r.status_code, 200, r.content)
        Membership.objects.filter(user=self.user).update(mobile_level="view")
        res, _ = phone_login(self.user.email, device(1), password="BrandNewPass123")
        self.assertEqual(res.status_code, 200)

    def test_success_signs_every_phone_out(self):
        c1, _ = phone_for(self.user, self.org, "full", n=1)
        c2, _ = phone_for(self.user, self.org, "full", n=2)
        self.assertEqual(c1.get(f"{BASE}/me/").status_code, 200)
        self.api.post(RESET, {"email": self.user.email}, format="json")
        self.confirm(sent_code())
        self.assertEqual(c1.get(f"{BASE}/me/").status_code, 401)
        self.assertEqual(c2.get(f"{BASE}/me/").status_code, 401)
        self.assertFalse(MobileSession.objects.filter(user=self.user, state="active").exists())

    def test_no_account_enumeration(self):
        known = self.api.post(RESET, {"email": self.user.email}, format="json")
        unknown = self.api.post(RESET, {"email": "nobody@example.com"}, format="json")
        self.assertEqual((known.status_code, body(known)), (unknown.status_code, body(unknown)))
        self.assertEqual(len(mail.outbox), 1)                       # only the real one got mail

    @override_settings(EMAIL_BACKEND="apps.mobile.tests.test_account_a1.BrokenMail")
    def test_a_mail_failure_looks_the_same(self):
        r = self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual((r.status_code, body(r)), (200, account_reply()))

    def test_wrong_code_five_times_kills_the_code(self):
        self.api.post(RESET, {"email": self.user.email}, format="json")
        good = sent_code()
        bad = "000000" if good != "000000" else "111111"
        for _ in range(5):
            r = self.confirm(bad)
            self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))
        self.assertEqual(self.confirm(good).status_code, 400)       # dead even with the right code

    def test_code_cannot_be_reused(self):
        self.api.post(RESET, {"email": self.user.email}, format="json")
        c = sent_code()
        self.assertEqual(self.confirm(c).status_code, 200)
        self.assertEqual(self.confirm(c, pw="Another1234567").status_code, 400)

    def test_sixty_second_cooldown_counts_only_codes_really_sent(self):
        for _ in range(2):
            self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(len(mail.outbox), 1)                       # the second was inside the 60 seconds
        # unknown addresses never start a clock and never send
        for _ in range(2):
            self.api.post(RESET, {"email": "nobody@example.com"}, format="json")
        self.assertEqual(len(mail.outbox), 1)
        cache.delete(f"mobile:reset_cooldown:{self.user.email}")
        self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(len(mail.outbox), 2)

    def test_the_ip_caps_match_the_desktop(self):
        from apps.mobile.views_account import MobileResetConfirmThrottle, MobileResetRequestThrottle
        self.assertEqual((MobileResetRequestThrottle.rate, MobileResetConfirmThrottle.rate), ("5/hour", "10/hour"))

    def test_integers_in_text_fields_are_a_400_and_only_code_may_be_a_number(self):
        for name in ("email", "new_password", "confirm_password"):
            p = {"email": self.user.email, "code": "123456", "new_password": "BrandNewPass123",
                 "confirm_password": "BrandNewPass123", name: 1234567890}
            r = self.api.post(CONFIRM, p, format="json")
            self.assertEqual((r.status_code, code(r)), (400, "missing_fields"), name)
        self.api.post(RESET, {"email": self.user.email}, format="json")
        r = self.confirm(int(sent_code()))
        self.assertEqual(r.status_code, 200, r.content)

    def test_guess_counter_is_atomic_not_read_then_write(self):
        import inspect
        from apps.mobile import views_account
        src = inspect.getsource(views_account.MobileResetConfirmView.post)
        self.assertIn("cache.incr", src)
        self.assertNotIn("cache.get(", src)

    def test_email_is_sent_by_the_background_task(self):
        from unittest import mock
        with mock.patch("apps.mobile.tasks.send_account_email_task.delay") as delay:
            self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(delay.call_count, 1)
        self.assertEqual(len(mail.outbox), 0)                       # nothing was sent inside the request

    def test_a_weak_password_is_refused_in_plain_words_and_does_not_burn_the_code(self):
        self.api.post(RESET, {"email": self.user.email}, format="json")
        c = sent_code()
        for weak in ("1234567890", "qwertyuiop", "password123"):
            r = self.confirm(c, pw=weak)
            self.assertEqual((r.status_code, code(r)), (400, "password_too_weak"), weak)
            self.assertNotIn("Invalid", body(r)["error"]["message"])
        unknown = self.api.post(CONFIRM, {"email": "nobody@example.com", "code": "123456", "new_password": "1234567890",
                                          "confirm_password": "1234567890"}, format="json")
        self.assertEqual(code(unknown), "password_too_weak")        # same answer for every address
        self.assertEqual(self.confirm(c).status_code, 200)          # the code still works with a good password

    def test_older_codes_stay_valid_if_the_new_one_could_not_be_sent(self):
        from unittest import mock
        from apps.authentication.models import PasswordResetOTP
        self.api.post(RESET, {"email": self.user.email}, format="json")
        first = sent_code()
        cache.delete(f"mobile:reset_cooldown:{self.user.email}")
        with mock.patch("apps.mobile.tasks.enqueue_email", side_effect=RuntimeError("queue and thread both failed")):
            r = self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(PasswordResetOTP.objects.filter(user=self.user, used=False).count(), 1)
        self.assertEqual(self.confirm(first).status_code, 200)

    def test_a_new_code_that_is_sent_retires_the_older_one(self):
        self.api.post(RESET, {"email": self.user.email}, format="json")
        first = sent_code()
        cache.delete(f"mobile:reset_cooldown:{self.user.email}")
        self.api.post(RESET, {"email": self.user.email}, format="json")
        second = sent_code()
        self.assertNotEqual(first, second)
        self.assertEqual(self.confirm(first).status_code, 400)
        self.assertEqual(self.confirm(second).status_code, 200)

    def test_only_five_sent_codes_an_hour_per_email(self):
        cache.set(f"mobile:reset_sent:{self.user.email}", 5, timeout=3600)
        self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(len(mail.outbox), 0)
        cache.delete(f"mobile:reset_sent:{self.user.email}")
        self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(cache.get(f"mobile:reset_sent:{self.user.email}"), 1)

    def test_bad_bodies_are_refused_not_500(self):
        for payload in ({}, {"email": 5}, {"email": ["a"]}, [1]):
            r = self.api.post(RESET, payload, format="json")
            self.assertEqual(r.status_code, 400, payload)
        r = self.api.post(CONFIRM, {"email": ["x"], "code": 1, "new_password": "a", "confirm_password": "a"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_short_password_and_mismatch_refused(self):
        self.api.post(RESET, {"email": self.user.email}, format="json")
        c = sent_code()
        self.assertEqual(code(self.confirm(c, pw="short")), "password_too_short")
        r = self.api.post(CONFIRM, {"email": self.user.email, "code": c, "new_password": "LongEnough123",
                                    "confirm_password": "Different12345"}, format="json")
        self.assertEqual(code(r), "password_mismatch")

    @override_settings(MOBILE_API_ENABLED=False)
    def test_kill_switch(self):
        r = self.api.post(RESET, {"email": self.user.email}, format="json")
        self.assertEqual((r.status_code, code(r)), (503, "mobile_disabled"))
        self.assertEqual(len(mail.outbox), 0)


def mail_code():
    return re.search(r"is: (\d{6})", mail.outbox[-1].body).group(1)


def account_reply():
    from apps.mobile.views_account import GENERIC_RESET_REPLY
    return GENERIC_RESET_REPLY


from django.core.mail.backends.base import BaseEmailBackend  # noqa: E402


class BrokenMail(BaseEmailBackend):
    def send_messages(self, messages):
        raise RuntimeError("smtp down")


@override_settings(**PHONE_ON, **MAIL)
class DeleteAccountTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("ada")
        self.org = make_org("Ada Shop", self.user)
        self.client_, self.data = phone_for(self.user, self.org, "full", n=1)
        self.other_phone, _ = phone_for(self.user, self.org, "full", n=2)

    def post(self, payload, client=None):
        return (client or self.client_).post(DELETE, payload, format="json")

    def go(self, client=None, **extra):
        """The full delete with 2-step off: first call mails a code (202), second call carries it."""
        payload = {"password": PASSWORD, "acknowledge_business_kept": True, **extra}
        r = self.post(payload, client)
        if r.status_code == 202:
            r = self.post({**payload, "email_code": mail_code()}, client)
        return r

    def test_get_explains_what_will_happen(self):
        r = self.client_.get(DELETE)
        self.assertEqual(r.status_code, 200)
        b = body(r)
        self.assertEqual(b["grace_days"], 30)
        self.assertEqual(b["retention_text"], account.ACCOUNT_DELETION_RETENTION_TEXT)
        self.assertEqual(b["sole_owner_of"], ["Ada Shop"])
        self.assertEqual((b["needs_authenticator_code"], b["needs_email_code"]), (False, True))
        self.assertNotIn("—", account.ACCOUNT_DELETION_RETENTION_TEXT)

    def test_without_2step_the_first_call_only_mails_a_code(self):
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, body(r)), (202, {"code_sent": True, "code_minutes": 15}))
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(AccountDeletionRequest.objects.exists())
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.client_.get(f"{BASE}/me/").status_code, 200)

    def test_wrong_password_never_mails_a_code(self):
        r = self.post({"password": "nope", "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, code(r)), (400, "wrong_password"))
        self.assertEqual(len(mail.outbox), 0)

    def test_wrong_password_does_nothing_and_counts_toward_lock(self):
        r = self.post({"password": "nope", "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, code(r)), (400, "wrong_password"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.failed_login_attempts, 1)
        self.assertFalse(AccountDeletionRequest.objects.exists())

    def test_five_wrong_passwords_lock_the_account(self):
        for _ in range(5):
            self.post({"password": "nope"})
        cache.delete(f"mobile:delete_attempts:{self.user.pk}")       # isolate the lock from the hourly cap
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, code(r)), (429, "account_locked"))

    def test_the_sixth_try_in_an_hour_is_refused_right_or_wrong(self):
        for _ in range(5):
            self.post({"password": PASSWORD})                       # right password, sole owner: a 409 each time
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, code(r)), (429, "too_many_attempts"))
        self.assertFalse(AccountDeletionRequest.objects.exists())

    def test_wrong_emailed_code_counts_toward_the_account_lock(self):
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": "000000"})
        self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 1)

    def test_wrong_authenticator_code_counts_toward_the_account_lock(self):
        turn_on_mfa(self.user)
        self.post({"password": PASSWORD, "acknowledge_business_kept": True, "mfa_code": "000000"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 1)

    def test_emailed_code_is_single_use(self):
        from apps.mobile.account_models import AccountDeletionCode
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        c = mail_code()
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": c})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(AccountDeletionRequest.objects.count(), 1)
        self.assertTrue(AccountDeletionCode.objects.get(user=self.user).used)

    def test_emailed_code_dies_after_five_wrong_guesses(self):
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        good = mail_code()
        bad = "000000" if good != "000000" else "111111"
        for _ in range(5):
            cache.delete(f"mobile:delete_attempts:{self.user.pk}")
            self.user.failed_login_attempts = 0
            self.user.save(update_fields=["failed_login_attempts"])
            self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": bad})
        cache.delete(f"mobile:delete_attempts:{self.user.pk}")
        self.user.failed_login_attempts = 0
        self.user.save(update_fields=["failed_login_attempts"])
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": good})
        self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))

    def test_emailed_code_expires_after_15_minutes(self):
        from apps.mobile.account_models import AccountDeletionCode
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        AccountDeletionCode.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": mail_code()})
        self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))

    def test_sole_owner_must_confirm_the_business_is_kept(self):
        r = self.post({"password": PASSWORD})
        self.assertEqual((r.status_code, code(r)), (409, "sole_owner_confirmation_needed"))
        self.assertIn("Ada Shop", body(r)["error"]["message"])
        self.assertFalse(AccountDeletionRequest.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_a_sole_owner_409_never_burns_a_good_code_or_counts_as_a_failed_password(self):
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        good = mail_code()
        r = self.post({"password": PASSWORD, "email_code": good})                 # forgot to confirm the business
        self.assertEqual((r.status_code, code(r)), (409, "sole_owner_confirmation_needed"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)
        from apps.mobile.account_models import AccountDeletionCode
        row = AccountDeletionCode.objects.get(user=self.user)
        self.assertEqual((row.used, row.attempts), (False, 0))
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": good})
        self.assertEqual(r.status_code, 200, r.content)

    def test_an_error_inside_the_business_lookup_still_puts_the_neutral_setting_back(self):
        from unittest import mock
        from apps.core.middleware import SENTINEL
        with mock.patch("apps.core.tenant_context._set_org") as set_org, \
                mock.patch("apps.tenancy.models.Organisation.objects") as orgs:
            orgs.filter.side_effect = RuntimeError("boom")
            with self.assertRaises(RuntimeError):
                account.sole_owner_businesses(self.user)
        self.assertEqual(set_org.call_args_list[-1].args[0], SENTINEL)

    def test_an_error_inside_anonymise_still_puts_the_neutral_setting_back(self):
        from unittest import mock
        from apps.core.middleware import SENTINEL
        from django.db.models.query import QuerySet
        real_update = QuerySet.update

        def update(qs, **kw):
            if qs.model.__name__ == "Membership":
                raise RuntimeError("boom")
            return real_update(qs, **kw)

        with mock.patch("apps.core.tenant_context._set_org") as set_org, \
                mock.patch.object(QuerySet, "update", update):
            with self.assertRaises(RuntimeError):
                account.anonymise_user(self.user)
        self.assertEqual(set_org.call_args_list[-1].args[0], SENTINEL)

    def test_success_signs_out_everything_and_locks_the_account(self):
        r = self.go()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(body(r)["grace_days"], 30)
        self.assertEqual(self.client_.get(f"{BASE}/me/").status_code, 401)
        self.assertEqual(self.other_phone.get(f"{BASE}/me/").status_code, 401)
        self.assertFalse(MobileSession.objects.filter(user=self.user, state="active").exists())
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        res, _ = phone_login(self.user.email, device(3))
        self.assertNotEqual(res.status_code, 200)
        row = AccountDeletionRequest.objects.get(user=self.user)
        self.assertAlmostEqual((row.scheduled_for - row.requested_at).days, 30, delta=0)
        self.assertEqual(row.sole_owner_of, ["Ada Shop"])
        self.assertEqual(len(mail.outbox), 2)                       # the code, then the confirmation

    def test_desktop_sign_in_is_refused_during_the_grace_period(self):
        self.go()
        r = APIClient().post("/api/v1/auth/login/", {"email": self.user.email, "password": PASSWORD}, format="json")
        self.assertNotEqual(r.status_code, 200)
        self.assertNotIn("access", json.loads(r.content or b"{}"))

    def test_authenticator_code_needed_when_2step_is_on(self):
        secret = turn_on_mfa(self.user)
        self.assertTrue(body(self.client_.get(DELETE))["needs_authenticator_code"])
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "mfa_code": "000000"})
        self.assertEqual((r.status_code, code(r)), (400, "invalid_code"))
        self.assertFalse(AccountDeletionRequest.objects.exists())
        self.user.failed_login_attempts = 0
        self.user.save(update_fields=["failed_login_attempts"])
        r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "mfa_code": pyotp.TOTP(secret).now()})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(len(mail.outbox), 1)                       # no emailed code with 2-step on

    def test_second_owner_means_no_extra_confirmation(self):
        second = make_user("bola")
        add_member(self.org, second, "owner", "off")
        r = self.post({"password": PASSWORD})
        self.assertEqual(r.status_code, 202)
        r = self.post({"password": PASSWORD, "email_code": mail_code()})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(AccountDeletionRequest.objects.get(user=self.user).sole_owner_of, [])
        self.assertTrue(Membership.objects.filter(organisation=self.org, user=second, is_active=True).exists())

    def test_a_second_request_while_one_is_waiting_is_refused(self):
        from apps.mobile.eligibility import Refusal
        self.go()
        self.user.is_active = True                       # as if support reopened the sign-in but not the request
        self.user.save(update_fields=["is_active"])
        account.send_delete_code(self.user)
        with self.assertRaises(Refusal) as cm:
            account.request_deletion(None, self.user, PASSWORD, "", True, mail_code())
        self.assertEqual(cm.exception.code, "already_requested")

    def test_a_racing_second_request_is_already_requested_not_a_500(self):
        from unittest import mock
        from django.db import IntegrityError
        self.post({"password": PASSWORD, "acknowledge_business_kept": True})
        c = mail_code()
        with mock.patch.object(AccountDeletionRequest.objects, "create", side_effect=IntegrityError("dup")):
            r = self.post({"password": PASSWORD, "acknowledge_business_kept": True, "email_code": c})
        self.assertEqual((r.status_code, code(r)), (409, "already_requested"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_view_level_phone_can_still_delete_own_account(self):
        c, _ = phone_for(self.user, self.org, "view", n=4)
        r = self.go(client=c)
        self.assertEqual(r.status_code, 200, r.content)

    def test_support_can_cancel_inside_the_30_days(self):
        self.go()
        self.assertTrue(account.cancel_deletion(self.user))
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(AccountDeletionRequest.objects.get(user=self.user).state, "cancelled")
        self.assertEqual(account.finalize_due_deletions(now=timezone.now() + timedelta(days=60)), 0)

    def test_nothing_happens_before_30_days_then_person_is_anonymised_records_stay(self):
        from apps.customers.models import Customer
        Customer.objects.create(organisation=self.org, name="Keep me")
        email = self.user.email
        self.go()
        self.assertEqual(account.finalize_due_deletions(now=timezone.now() + timedelta(days=29)), 0)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, email)
        self.assertEqual(account.finalize_due_deletions(now=timezone.now() + timedelta(days=31)), 1)
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.email, email)
        self.assertTrue(self.user.email.endswith("@deleted.invalid"))
        self.assertEqual((self.user.first_name, self.user.last_name), ("Deleted", "user"))
        self.assertEqual(self.user.phone, "")
        self.assertFalse(self.user.has_usable_password() and self.user.check_password(PASSWORD))
        self.assertEqual(AccountDeletionRequest.objects.get(user=self.user).state, "done")
        self.assertTrue(Customer.objects.filter(organisation=self.org, name="Keep me").exists())
        self.assertTrue(Membership.objects.filter(organisation=self.org, user=self.user, is_active=False).exists())
        self.assertEqual(account.finalize_due_deletions(now=timezone.now() + timedelta(days=40)), 0)

    def test_a_failed_anonymise_is_logged_at_error_level_and_sent_to_sentry(self):
        from unittest import mock
        self.go()
        with mock.patch("apps.mobile.account.anonymise_user", side_effect=RuntimeError("boom")), \
                mock.patch("sentry_sdk.capture_exception") as cap, \
                self.assertLogs("apps.mobile.account", level="ERROR") as logs:
            done = account.finalize_due_deletions(now=timezone.now() + timedelta(days=31))
        self.assertEqual(done, 0)
        self.assertEqual(cap.call_count, 1)
        self.assertIn("FAILED", logs.output[0])
        self.assertEqual(AccountDeletionRequest.objects.get(user=self.user).state, "pending")   # retried tomorrow

    def test_old_email_is_freed_after_anonymise(self):
        email = self.user.email
        self.go()
        account.finalize_due_deletions(now=timezone.now() + timedelta(days=31))
        self.assertFalse(User.objects.filter(email=email).exists())

    def test_a_pass_is_needed(self):
        r = APIClient().post(DELETE, {"password": PASSWORD}, format="json")
        self.assertIn(r.status_code, (401, 403))

    def test_bad_body_is_a_clean_400(self):
        r = self.client_.post(DELETE, [1, 2], format="json")
        self.assertEqual(r.status_code, 400)


@override_settings(**PHONE_ON)
class PlanStatusTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("ada")
        self.org = make_org("Ada Shop", self.user)
        self.client_, self.data = phone_for(self.user, self.org, "view")
        from apps.subscriptions.models import Plan, Subscription
        plan = Plan.objects.create(name="Starter", slug="starter-x")
        sub = Subscription.objects.create(plan=plan, status="active")
        type(self.org).objects.filter(pk=self.org.pk).update(subscription=sub)
        self.org.refresh_from_db()

    def test_active_plan_shows_name_state_and_end_date_and_no_money(self):
        from apps.subscriptions.models import Subscription
        sub = self.org.subscription
        end = timezone.now() + timedelta(days=20)
        Subscription.objects.filter(pk=sub.pk).update(status="active", current_period_end=end)
        r = self.client_.get(PLAN, HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(r.status_code, 200, r.content)
        b = body(r)
        self.assertEqual(set(b), {"plan_name", "state", "is_active", "ends_on", "message"})
        self.assertEqual((b["state"], b["is_active"], b["message"]), ("active", True, ""))
        self.assertEqual(b["ends_on"], end.date().isoformat())
        self.assertEqual(b["plan_name"], sub.plan.name)

    def test_trial_and_expired(self):
        from apps.subscriptions.models import Subscription
        sub = self.org.subscription
        Subscription.objects.filter(pk=sub.pk).update(status="trialing", trial_end=timezone.now() + timedelta(days=5))
        b = body(self.client_.get(PLAN, HTTP_X_ORGANISATION_ID=str(self.org.id)))
        self.assertEqual((b["state"], b["is_active"]), ("trial", True))
        Subscription.objects.filter(pk=sub.pk).update(status="trialing", trial_end=timezone.now() - timedelta(days=1))
        b = body(self.client_.get(PLAN, HTTP_X_ORGANISATION_ID=str(self.org.id)))
        self.assertEqual((b["state"], b["is_active"]), ("expired", False))
        self.assertIn("desktop", b["message"])
        self.assertNotIn("\u2014", b["message"])
        Subscription.objects.filter(pk=sub.pk).update(status="canceled")
        self.assertEqual(body(self.client_.get(PLAN, HTTP_X_ORGANISATION_ID=str(self.org.id)))["state"], "canceled")

    def test_read_only_and_needs_a_business_the_person_belongs_to(self):
        r = self.client_.post(PLAN, {}, format="json", HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual(r.status_code, 403)
        stranger = make_org("Zed", make_user("zed"))
        access = self.data["tokens"]["access"]
        r = phone_client(access, stranger.id).get(PLAN)
        self.assertEqual((r.status_code, code(r)), (403, "not_a_member"))
        self.assertEqual(phone_client(access).get(PLAN).status_code, 400)       # business header is required

    def test_level_off_cannot_read_it(self):
        Membership.objects.filter(user=self.user, organisation=self.org).update(mobile_level="off")
        r = self.client_.get(PLAN, HTTP_X_ORGANISATION_ID=str(self.org.id))
        self.assertEqual((r.status_code, code(r)), (403, "mobile_access_off"))


class AllowListStillSoundTest(TestCase):
    def test_allowlist_validates(self):
        from apps.mobile.allowlist import validate_allowlist
        self.assertEqual(validate_allowlist(), [])
