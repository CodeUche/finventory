from django.conf import settings
from django.test import SimpleTestCase


class CorsIdempotencyHeaderTests(SimpleTestCase):
    def test_browser_may_send_the_idempotency_key_header(self):
        # The web build sends this header on void, refund, payment, sale and
        # store-credit calls. Without it the browser blocks the call.
        self.assertIn("idempotency-key", [h.lower() for h in settings.CORS_ALLOW_HEADERS])
