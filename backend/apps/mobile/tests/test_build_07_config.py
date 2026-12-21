"""Step 7: settings, boot check, throttle scopes, cleanup and its schedule."""

import os
import subprocess
import sys
from datetime import timedelta

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.mobile.models import MobileRefreshToken, MobileSession

from .build_helpers import PHONE_ON, make_org, make_user, phone_for

_BASE_ENV = {
    "SECRET_KEY": "x" * 50,
    "DATABASE_URL": "postgres://u:p@localhost:5432/d",
    "ADMIN_URL": "a1b2c3d4e5f6a1b2/",
    "DEBUG": "False",
    "FIELD_ENCRYPTION_KEY": "f" * 40,
    "TIME_ZONE": "Africa/Lagos",
}
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def boot(extra):
    env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
    env.update(_BASE_ENV)
    env.update(extra)
    env["DJANGO_SETTINGS_MODULE"] = "config.settings.production"
    return subprocess.run([sys.executable, "-c", "import django; django.setup()"], cwd=_BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=60)


class BootCheckTest(TestCase):
    def test_switch_on_without_a_key_refuses_to_boot(self):
        r = boot({"MOBILE_API_ENABLED": "True"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_SIGNING_KEY", r.stderr)

    def test_switch_on_with_a_short_key_refuses_to_boot(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "short"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_SIGNING_KEY", r.stderr)

    def test_the_web_secret_is_not_accepted_as_the_phone_key(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "x" * 50})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_SIGNING_KEY", r.stderr)

    def test_a_good_separate_key_boots(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50,
                  "MOBILE_CODE_HMAC_KEY": "h" * 50})
        self.assertEqual(r.returncode, 0, r.stderr[-800:])

    def test_switch_on_without_the_code_key_refuses_to_boot(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_CODE_HMAC_KEY", r.stderr)

    def test_switch_on_with_a_short_code_key_refuses_to_boot(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50, "MOBILE_CODE_HMAC_KEY": "short"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_CODE_HMAC_KEY", r.stderr)

    def test_the_code_key_may_not_reuse_another_key(self):
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50, "MOBILE_CODE_HMAC_KEY": "m" * 50})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MOBILE_CODE_HMAC_KEY", r.stderr)

    def test_the_boot_message_never_shows_the_key(self):
        secret = "z" * 7 + "UNIQUE-KEY-TEXT"
        r = boot({"MOBILE_API_ENABLED": "True", "MOBILE_SIGNING_KEY": "m" * 50, "MOBILE_CODE_HMAC_KEY": secret})
        self.assertNotIn(secret, r.stderr + r.stdout)

    def test_switch_off_needs_no_code_key(self):
        r = boot({"MOBILE_SIGNING_KEY": "m" * 50})
        self.assertEqual(r.returncode, 0, r.stderr[-800:])

    def test_switch_off_and_no_key_still_boots_so_deploys_are_safe(self):
        r = boot({})
        self.assertEqual(r.returncode, 0, r.stderr[-800:])

    def test_a_key_set_while_switch_off_is_still_checked(self):
        r = boot({"MOBILE_SIGNING_KEY": "short"})
        self.assertNotEqual(r.returncode, 0)


class SettingsTest(TestCase):
    def test_throttle_scopes_exist(self):
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        for scope in ("mobile_login", "mobile_mfa", "mobile_refresh"):
            self.assertIn(scope, rates)
        from apps.mobile.throttles import MobileLoginThrottle, MobileMfaThrottle, MobileRefreshThrottle
        for cls in (MobileLoginThrottle, MobileMfaThrottle, MobileRefreshThrottle):
            self.assertIn(cls.scope, rates)

    def test_safe_defaults(self):
        from config.settings import base
        self.assertFalse(base.MOBILE_API_ENABLED)
        self.assertFalse(base.MOBILE_ALLOW_EXPENSE_CREATE)
        self.assertEqual(base.MOBILE_ACCESS_SECONDS, 600)
        self.assertEqual(base.MOBILE_REFRESH_IDLE_DAYS, 14)
        self.assertEqual(base.MOBILE_SESSION_MAX_DAYS, 30)

    def test_auth_classes_and_renderer_wiring(self):
        rf = settings.REST_FRAMEWORK
        self.assertIn("apps.mobile.authentication.MobileAuthentication", rf["DEFAULT_AUTHENTICATION_CLASSES"])
        self.assertEqual(rf["DEFAULT_RENDERER_CLASSES"], ["apps.mobile.renderers.MobileAwareJSONRenderer"])

    def test_cleanup_is_scheduled_daily(self):
        entry = settings.CELERY_BEAT_SCHEDULE["cleanup-mobile-sessions-daily"]
        self.assertEqual(entry["task"], "mobile.cleanup_mobile_sessions")

    def test_the_task_is_registered(self):
        from config.celery import app
        app.loader.import_default_modules()
        self.assertIn("mobile.cleanup_mobile_sessions", app.tasks)


@override_settings(**PHONE_ON)
class CleanupTest(TestCase):
    def setUp(self):
        self.owner = make_user("ada")
        self.org = make_org("Ada Shop", self.owner)

    def test_cleanup_removes_old_rows_and_keeps_live_ones(self):
        _, data = phone_for(self.owner, self.org, "full")
        live = MobileSession.objects.get()
        old_revoked = MobileSession.objects.create(
            user=self.owner, device_id="old-1", platform="android", absolute_expires_at=timezone.now(),
            state="revoked", revoked_at=timezone.now() - timedelta(days=100),
        )
        recent_revoked = MobileSession.objects.create(
            user=self.owner, device_id="old-2", platform="android", absolute_expires_at=timezone.now(),
            state="revoked", revoked_at=timezone.now() - timedelta(days=5),
        )
        MobileRefreshToken.objects.create(
            session=recent_revoked, token_hash="a" * 64, expires_at=timezone.now() - timedelta(days=3),
        )
        keep_token = MobileRefreshToken.objects.create(
            session=recent_revoked, token_hash="b" * 64, expires_at=timezone.now() + timedelta(days=3), state="retired",
        )
        call_command("cleanup_mobile_sessions")
        ids = set(MobileSession.objects.values_list("id", flat=True))
        self.assertIn(live.id, ids)
        self.assertIn(recent_revoked.id, ids)
        self.assertNotIn(old_revoked.id, ids)
        self.assertEqual(list(MobileRefreshToken.objects.filter(session=recent_revoked)), [keep_token])
        # the live session still has its active pass and still works
        self.assertTrue(MobileRefreshToken.objects.filter(session=live, state="active").exists())

    def test_the_task_runs(self):
        from apps.mobile.tasks import cleanup_mobile_sessions_task
        self.assertEqual(cleanup_mobile_sessions_task(), {"refresh_rows": 0, "sessions": 0, "daily_totals": 0})
