"""
Phone passes.

Access pass: signed text (Django signing, its own key and salt), 10 minutes, carries only
session id, user id, the user's token version and the audience. No email, name, role,
business or level: all of those are read live on every request.

Refresh pass: 48 random bytes, shown once, stored only as a SHA-256 hash (the pass is random,
so a fast hash is the right tool; there is nothing to guess).
"""

import hashlib
import secrets

from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured

ACCESS_SALT = "audity.mobile.access.v1"
MFA_SALT = "audity.mobile.mfa.v1"
AUDIENCE = "audity-mobile"
PREFIX = "m1."
MFA_CHALLENGE_SECONDS = 300


class InvalidPass(Exception):
    """The text is not a valid, current phone access pass (or challenge)."""


def _key() -> str:
    key = getattr(settings, "MOBILE_SIGNING_KEY", "") or ""
    if len(key) < 32:
        # Never fall back to the web SECRET_KEY: one key per channel.
        raise ImproperlyConfigured("MOBILE_SIGNING_KEY is not set (or too short).")
    return key


def make_access_pass(session, user) -> str:
    payload = {"s": str(session.id), "u": str(user.id), "v": int(user.token_version or 0), "aud": AUDIENCE}
    return PREFIX + signing.dumps(payload, key=_key(), salt=ACCESS_SALT, compress=False)


def read_access_pass(text: str) -> dict:
    if not text.startswith(PREFIX):
        raise InvalidPass("format")
    try:
        payload = signing.loads(
            text[len(PREFIX):], key=_key(), salt=ACCESS_SALT,
            max_age=settings.MOBILE_ACCESS_SECONDS, fallback_keys=[],
        )
    except signing.BadSignature as exc:      # includes SignatureExpired
        raise InvalidPass("signature") from exc
    if not isinstance(payload, dict) or payload.get("aud") != AUDIENCE:
        raise InvalidPass("audience")
    if not all(k in payload for k in ("s", "u", "v")):
        raise InvalidPass("shape")
    return payload


def make_mfa_challenge(user, device_id: str) -> tuple[str, str]:
    """A 5-minute challenge bound to this person and this install. Returns (text, nonce)."""
    nonce = secrets.token_urlsafe(16)
    payload = {"u": str(user.id), "d": device_id, "n": nonce}
    return signing.dumps(payload, key=_key(), salt=MFA_SALT, compress=False), nonce


def read_mfa_challenge(text: str) -> dict:
    try:
        payload = signing.loads(
            text, key=_key(), salt=MFA_SALT, max_age=MFA_CHALLENGE_SECONDS, fallback_keys=[],
        )
    except signing.SignatureExpired as exc:
        raise InvalidPass("expired") from exc
    except signing.BadSignature as exc:
        raise InvalidPass("signature") from exc
    if not isinstance(payload, dict) or not all(k in payload for k in ("u", "d", "n")):
        raise InvalidPass("shape")
    return payload


def new_refresh_secret() -> str:
    return secrets.token_urlsafe(48)


def hash_refresh(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()
