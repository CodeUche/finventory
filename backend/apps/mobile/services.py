"""
Phone sign-in, 2-step, refresh with rotation and reuse alarm, revoke.

Rules (server_design.md section 4 and 7):
  * No pass is created before the password AND (if on) the 2-step code are accepted.
  * Refresh re-applies every account rule, re-reads the pass row inside the session lock, and
    never touches the password lock counters.
  * A refresh pass is swapped on every use. A swapped pass shown again is the alarm (session
    revoked), except ONE re-issue inside a 30-second grace window for a lost reply.
"""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.core.utils import get_client_ip

from . import tokens
from .eligibility import Refusal, check_account, usable_memberships
from .models import MobileRefreshToken, MobileSession

logger = logging.getLogger(__name__)
User = get_user_model()

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,20}$")
_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,100}$")


def clean_device(raw) -> dict:
    """Validate the device block sent at sign-in. Raises Refusal(400)."""
    if not isinstance(raw, dict):
        raise Refusal(400, "device_required", "Device details are required.")
    device_id = str(raw.get("device_id", "")).strip()
    platform = str(raw.get("platform", "")).strip().lower()
    name = str(raw.get("name", "")).strip()
    version = str(raw.get("app_version", "")).strip()
    if not _DEVICE_ID_RE.match(device_id):
        raise Refusal(400, "device_invalid", "Device id is not valid.")
    if platform not in ("android", "ios"):
        raise Refusal(400, "device_invalid", "Platform must be android or ios.")
    if not _NAME_RE.match(name):
        raise Refusal(400, "device_invalid", "Device name is not valid.")
    if version and not _VERSION_RE.match(version):
        raise Refusal(400, "device_invalid", "App version is not valid.")
    return {"device_id": device_id, "platform": platform, "name": name, "app_version": version}


# ── audit helpers ─────────────────────────────────────────────────────────────

def audit(request, user, object_repr: str, changes: dict | None = None, organisation=None, action=None):
    """Write one audit entry. Never raises: auditing must not break sign-in."""
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=action or AuditLog.LOGIN, user=user, organisation=organisation,
            model_name="mobile/session", object_id=(changes or {}).get("session", ""),
            object_repr=object_repr, changes=changes or {}, request=request,
        )
    except Exception:
        logger.warning("mobile audit entry failed", exc_info=True)


# ── session and pass creation ─────────────────────────────────────────────────

def _issue_pass_pair(session, user, now=None):
    """Create the next active refresh pass for this session and the matching access pass."""
    now = now or timezone.now()
    secret = tokens.new_refresh_secret()
    idle_end = now + timedelta(days=settings.MOBILE_REFRESH_IDLE_DAYS)
    expires = min(idle_end, session.absolute_expires_at)
    row = MobileRefreshToken.objects.create(
        session=session, token_hash=tokens.hash_refresh(secret), created_at=now, expires_at=expires,
    )
    return row, {
        "access": tokens.make_access_pass(session, user),
        "access_expires_in": settings.MOBILE_ACCESS_SECONDS,
        "refresh": secret,
        "refresh_expires_at": expires.isoformat(),
        "session_expires_at": session.absolute_expires_at.isoformat(),
    }


def revoke_session(session, reason: str) -> bool:
    """End one phone session. Returns True if it was active."""
    changed = MobileSession.objects.filter(pk=session.pk, state=MobileSession.State.ACTIVE).update(
        state=MobileSession.State.REVOKED, revoked_at=timezone.now(), revoked_reason=reason[:40],
    )
    return bool(changed)


def revoke_all_for_user(user, reason: str, except_session_id=None) -> int:
    qs = MobileSession.objects.filter(user=user, state=MobileSession.State.ACTIVE)
    if except_session_id is not None:
        qs = qs.exclude(pk=except_session_id)
    return qs.update(state=MobileSession.State.REVOKED, revoked_at=timezone.now(), revoked_reason=reason[:40])


def _complete_login(request, user, device: dict) -> dict:
    """Both factors are accepted. Check the person has somewhere to go, then create the session."""
    if not usable_memberships(user):
        raise Refusal(403, "mobile_access_off",
                      "Your business has not turned on the phone app for you. Ask the owner.")
    now = timezone.now()
    ip = get_client_ip(request) or None
    with transaction.atomic():
        # A new full sign-in on the same install replaces that install's older session.
        MobileSession.objects.filter(
            user=user, device_id=device["device_id"], state=MobileSession.State.ACTIVE,
        ).update(state=MobileSession.State.REVOKED, revoked_at=now, revoked_reason="replaced")
        session = MobileSession.objects.create(
            user=user, device_id=device["device_id"], device_name=device["name"],
            platform=device["platform"], app_version=device["app_version"],
            created_at=now, absolute_expires_at=now + timedelta(days=settings.MOBILE_SESSION_MAX_DAYS),
            last_used_at=now, last_ip=ip, user_token_version=int(user.token_version or 0),
        )
        _row, passes = _issue_pass_pair(session, user, now)
    # Counters are cleared only now, after the whole sign-in succeeded (review finding 10).
    User.objects.filter(pk=user.pk).update(
        failed_login_attempts=0, locked_until=None, last_login_ip=ip,
    )
    audit(request, user, "phone signed in",
          {"session": str(session.id), "platform": session.platform}, action=None)
    return {"session_id": str(session.id), "tokens": passes}


# ── sign-in ───────────────────────────────────────────────────────────────────


def _atomic_incr(key, timeout):
    """Add one to a cache counter in a single step, so parallel wrong guesses are all counted."""
    cache.add(key, 0, timeout=timeout)
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=timeout)
        return 1


def record_failed_password(user):
    """Count one wrong password with a database-side increment (parallel guesses cannot slip past),
    and start the lock when the limit is reached. Same limits as the desktop sign-in."""
    from django.db.models import F
    from apps.authentication.views import LOCKOUT_MINUTES, MAX_LOGIN_ATTEMPTS

    User.objects.filter(pk=user.pk).update(failed_login_attempts=F("failed_login_attempts") + 1)
    user.refresh_from_db(fields=["failed_login_attempts"])
    if user.failed_login_attempts >= MAX_LOGIN_ATTEMPTS:
        User.objects.filter(pk=user.pk).update(locked_until=timezone.now() + timedelta(minutes=LOCKOUT_MINUTES))
        user.refresh_from_db(fields=["locked_until"])


def password_signin(request, email: str, password: str, device_raw) -> dict:
    from apps.authentication.views import LOCKOUT_MINUTES, MAX_LOGIN_ATTEMPTS

    if not getattr(settings, "MOBILE_API_ENABLED", False):
        raise Refusal(503, "mobile_disabled", "The phone app is switched off.")
    device = clean_device(device_raw)
    email = (email or "").lower().strip()
    if not email or not password:
        raise Refusal(400, "missing_fields", "Email and password are required.")

    user = User.objects.filter(email=email).first()
    if user is not None and user.is_locked:
        raise Refusal(429, "account_locked", f"Too many failed attempts. Please try again in {LOCKOUT_MINUTES} minutes.")

    authed = authenticate(request=request, email=email, password=password)
    if authed is None:
        if user is not None:
            record_failed_password(user)
        raise Refusal(401, "invalid_credentials", "Invalid email or password.")
    user = authed

    try:
        check_account(user)
    except Refusal as exc:
        audit(request, user, "phone sign-in refused", {"reason": exc.code})
        raise

    if user.mfa_enabled:
        challenge, _nonce = tokens.make_mfa_challenge(user, device["device_id"])
        return {"mfa_required": True, "mfa_token": challenge, "_device": device}
    return _complete_login(request, user, device)


def check_second_factor(user, code: str) -> bool:
    """True if `code` is a valid authenticator code or an unused backup code (which is then consumed,
    inside a row lock so two requests cannot spend the same one)."""
    import pyotp
    from apps.authentication.views import _check_code

    code = str(code or "").strip()
    if not code:
        return False
    if user.mfa_secret and pyotp.TOTP(user.mfa_secret).verify(code, valid_window=1):
        return True
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        codes = list(locked.mfa_backup_codes or [])
        for stored in codes:
            if _check_code(code, stored):
                codes.remove(stored)
                locked.mfa_backup_codes = codes
                locked.save(update_fields=["mfa_backup_codes"])
                return True
    return False


def _challenge_keys(nonce: str):
    return f"mobile:mfa_wrong:{nonce}", f"mobile:mfa_spent:{nonce}"


def mfa_signin(request, mfa_token: str, code: str, device_raw) -> dict:
    from apps.authentication.views import MFA_CHALLENGE_MAX_AGE, MFA_MAX_ATTEMPTS, _mfa_attempts_key

    if not getattr(settings, "MOBILE_API_ENABLED", False):
        raise Refusal(503, "mobile_disabled", "The phone app is switched off.")
    device = clean_device(device_raw)
    code = str(code or "").strip()
    if not mfa_token or not code:
        raise Refusal(400, "missing_fields", "mfa_token and code are required.")
    try:
        challenge = tokens.read_mfa_challenge(mfa_token)
    except tokens.InvalidPass as exc:
        code_ = "token_expired" if str(exc) == "expired" else "invalid_token"
        raise Refusal(400, code_, "This sign-in step has expired. Please sign in again.")
    if challenge["d"] != device["device_id"]:
        raise Refusal(400, "invalid_token", "Invalid sign-in step.")

    user = User.objects.filter(pk=challenge["u"], is_active=True).first()
    if user is None:
        raise Refusal(400, "invalid_token", "Invalid sign-in step.")
    check_account(user)
    if not user.mfa_enabled:
        raise Refusal(400, "invalid_token", "Invalid sign-in step.")

    wrong_key, spent_key = _challenge_keys(challenge["n"])
    user_key = _mfa_attempts_key(user.pk)
    if cache.get(wrong_key, 0) >= MFA_MAX_ATTEMPTS or cache.get(user_key, 0) >= MFA_MAX_ATTEMPTS:
        raise Refusal(400, "too_many_attempts", "Too many incorrect codes. Please sign in again in 5 minutes.")

    ok = check_second_factor(user, code)
    if not ok:
        _atomic_incr(wrong_key, MFA_CHALLENGE_MAX_AGE)
        _atomic_incr(user_key, MFA_CHALLENGE_MAX_AGE)
        raise Refusal(400, "invalid_code", "Invalid authenticator code.")

    # Single use: the first completion marks the challenge spent; a second one is refused.
    if not cache.add(spent_key, 1, timeout=MFA_CHALLENGE_MAX_AGE * 2):
        raise Refusal(400, "invalid_token", "This sign-in step was already used.")
    cache.delete(user_key)
    return _complete_login(request, user, device)


# ── refresh ───────────────────────────────────────────────────────────────────

def _session_brake(session_id) -> None:
    """20 refreshes per hour per phone session (a busy phone uses about 6). Raises Refusal(429)."""
    key = f"mobile:refresh_count:{session_id}"
    added = cache.add(key, 1, timeout=3600)
    if added:
        return
    try:
        count = cache.incr(key)
    except ValueError:
        cache.add(key, 1, timeout=3600)
        return
    if count > settings.MOBILE_REFRESH_PER_SESSION_PER_HOUR:
        raise Refusal(429, "mobile_refresh_rate", "Too many renewals. Please wait a little.")


def refresh(request, secret: str) -> dict:
    if not getattr(settings, "MOBILE_API_ENABLED", False):
        raise Refusal(503, "mobile_disabled", "The phone app is switched off.")
    secret = str(secret or "")
    if not secret or len(secret) > 200:
        raise Refusal(401, "mobile_pass_invalid", "Invalid refresh pass.")
    digest = tokens.hash_refresh(secret)

    # Find the session first (no lock), then lock the session and decide from a fresh read.
    probe = MobileRefreshToken.objects.filter(token_hash=digest).values_list("session_id", flat=True).first()
    if probe is None:
        raise Refusal(401, "mobile_pass_invalid", "Invalid refresh pass.")
    _session_brake(probe)

    now = timezone.now()
    ended = None            # a Refusal to raise AFTER the transaction commits (so revokes persist)
    alarm = False
    result = None
    with transaction.atomic():
        session = MobileSession.objects.select_for_update().select_related("user").get(pk=probe)
        row = MobileRefreshToken.objects.select_for_update().filter(token_hash=digest, session=session).first()
        if row is None:
            raise Refusal(401, "mobile_pass_invalid", "Invalid refresh pass.")
        user = session.user

        if session.state != MobileSession.State.ACTIVE or session.absolute_expires_at <= now:
            ended = Refusal(401, "mobile_session_ended", "This phone has been signed out.")
        elif int(user.token_version or 0) != session.user_token_version:
            revoke_session(session, "password_changed")
            ended = Refusal(401, "mobile_session_ended", "Please sign in again.")
        else:
            try:
                check_account(user)
                if not usable_memberships(user):
                    raise Refusal(403, "mobile_access_off", "Phone access is off for all your businesses.")
            except Refusal as exc:
                revoke_session(session, "no_longer_eligible")
                ended = exc

        if ended is None:
            if row.state == MobileRefreshToken.State.ACTIVE:
                if row.expires_at <= now:
                    ended = Refusal(401, "mobile_pass_invalid", "This refresh pass has expired.")
                else:
                    row.state = MobileRefreshToken.State.USED
                    row.used_at = now
                    row.save(update_fields=["state", "used_at"])
                    new_row, passes = _issue_pass_pair(session, user, now)
                    row.successor = new_row
                    row.save(update_fields=["successor"])
                    result = passes
            elif row.state == MobileRefreshToken.State.USED:
                within = row.used_at and (now - row.used_at) <= timedelta(seconds=settings.MOBILE_REFRESH_GRACE_SECONDS)
                succ = row.successor
                if within and not row.grace_used and succ is not None and succ.state == MobileRefreshToken.State.ACTIVE:
                    # Lost reply: retire the unused successor, issue one fresh pass. Once only.
                    row.grace_used = True
                    row.save(update_fields=["grace_used"])
                    succ.state = MobileRefreshToken.State.SUPERSEDED
                    succ.used_at = now
                    succ.save(update_fields=["state", "used_at"])
                    new_row, passes = _issue_pass_pair(session, user, now)
                    succ.successor = new_row
                    succ.save(update_fields=["successor"])
                    result = passes
                else:
                    revoke_session(session, "reuse_alarm")
                    ended = Refusal(401, "mobile_session_ended", "This phone was signed out for your safety.")
                    alarm = True
            else:  # superseded
                revoke_session(session, "reuse_alarm")
                ended = Refusal(401, "mobile_session_ended", "This phone was signed out for your safety.")
                alarm = True

        if ended is None:
            MobileSession.objects.filter(pk=session.pk).update(
                last_used_at=now, last_ip=get_client_ip(request) or session.last_ip,
            )

    if ended is not None:
        if alarm:
            audit(request, user, "phone refresh pass reused: session revoked",
                  {"session": str(session.id), "platform": session.platform})
        raise ended
    return result
