"""CORS for the Android app: https://localhost on /api/v1/mobile/ only; desktop origins unchanged."""

from django.test import TestCase, override_settings

PHONE_PATH = "/api/v1/mobile/auth/login/"
DESKTOP_PATH = "/api/v1/customers/"
NEEDED = ("authorization", "content-type", "idempotency-key", "x-organisation-id", "x-client-created-at")


def preflight(client, path, origin):
    return client.options(path, HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                          HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,idempotency-key")


class PhoneCorsTest(TestCase):
    def test_android_page_origin_is_allowed_on_the_phone_path_with_all_needed_headers(self):
        r = preflight(self.client, PHONE_PATH, "https://localhost")
        self.assertEqual(r["Access-Control-Allow-Origin"], "https://localhost")
        allowed = {h.strip().lower() for h in r["Access-Control-Allow-Headers"].split(",")}
        for name in NEEDED:
            self.assertIn(name, allowed, name)
        self.assertIn("POST", r["Access-Control-Allow-Methods"])

    def test_the_real_request_gets_the_header_too(self):
        r = self.client.post(PHONE_PATH, {}, content_type="application/json", HTTP_ORIGIN="https://localhost")
        self.assertEqual(r["Access-Control-Allow-Origin"], "https://localhost")

    def test_android_page_origin_is_not_allowed_on_desktop_routes(self):
        for path in (DESKTOP_PATH, "/api/v1/auth/login/", "/api/v1/sales/invoices/", "/api/v1/mobilex/"):
            r = preflight(self.client, path, "https://localhost")
            self.assertNotIn("Access-Control-Allow-Origin", r, path)

    def test_a_look_alike_path_or_origin_is_refused(self):
        self.assertNotIn("Access-Control-Allow-Origin", preflight(self.client, "/api/v1/mobile", "https://localhost"))
        for origin in ("https://localhost.evil.com", "https://evil.com", "http://localhost:8080",
                       "https://localhost:3000"):
            r = preflight(self.client, PHONE_PATH, origin)
            self.assertNotIn("Access-Control-Allow-Origin", r, origin)

    def test_the_old_android_scheme_still_works_on_the_phone_path(self):
        self.assertEqual(preflight(self.client, PHONE_PATH, "capacitor://localhost")["Access-Control-Allow-Origin"],
                         "capacitor://localhost")

    def test_desktop_origins_are_unchanged(self):
        from django.conf import settings
        for origin in ("http://tauri.localhost", "tauri://localhost"):
            self.assertIn(origin, settings.CORS_ALLOWED_ORIGINS)
            r = preflight(self.client, DESKTOP_PATH, origin)
            self.assertEqual(r["Access-Control-Allow-Origin"], origin, origin)
        self.assertNotIn("https://localhost", settings.CORS_ALLOWED_ORIGINS)

    @override_settings(MOBILE_CORS_ORIGINS=[])
    def test_switching_the_list_off_closes_it(self):
        self.assertNotIn("Access-Control-Allow-Origin", preflight(self.client, PHONE_PATH, "https://localhost"))
