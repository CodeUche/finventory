"""
Keyed hashes for the short emailed codes of the phone app (password reset and account deletion).

A 6-digit code has only a million possibilities, so a plain hash of it is worthless if the table
leaks: anyone could try all of them in a second. These hashes are HMAC-SHA256 under a key that
lives only in the server settings (MOBILE_CODE_HMAC_KEY, never in the database or the logs), so a
copy of the table alone cannot be reversed. The purpose and the person are part of what is signed,
so a reset code can never pass as a deletion code and one person's hash never matches another's.

Compare with codes_match (constant time). Never log the key or a code.
"""

import hashlib
import hmac

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

MIN_KEY_LENGTH = 32


def _key() -> bytes:
    key = getattr(settings, "MOBILE_CODE_HMAC_KEY", "") or ""
    if len(key) < MIN_KEY_LENGTH:
        # Fail closed: without a real key a code check is not safe, so nothing is checked.
        raise ImproperlyConfigured("MOBILE_CODE_HMAC_KEY is missing or too short.")
    return key.encode("utf-8")


def code_digest(purpose: str, user, code) -> str:
    message = f"{purpose}:{user.pk}:{str(code).strip()}".encode("utf-8")
    return hmac.new(_key(), message, hashlib.sha256).hexdigest()


def codes_match(expected_digest: str, purpose: str, user, code) -> bool:
    return hmac.compare_digest(str(expected_digest or ""), code_digest(purpose, user, code))
