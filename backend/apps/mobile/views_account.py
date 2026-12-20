"""
Phone account endpoints added for v1.0: password reset by emailed code, delete my account,
read-only plan status. SECURITY SENSITIVE: reset and delete (reviewed before any merge).

Password reset reuses the desktop reset (same emailed 6-digit code, same single-use, 15-minute,
5-wrong-guess rules, same sign-out of every phone on success). The phone versions differ only by:
  * the phone kill switch applies
  * the same reply whether or not the email is registered (no account enumeration, and a mail
    failure is not shown to the caller)
  * their own throttles, and a per-email brake on how many codes can be sent in an hour
"""

import logging

from django.conf import settings
from django.core.cache import cache
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from . import account
from .eligibility import Refusal
from .views import _PhoneView, _error

logger = logging.getLogger(__name__)

GENERIC_RESET_REPLY = {"message": "If that email is registered, a reset code has been sent."}


class MobileResetRequestThrottle(AnonRateThrottle):
    scope = "mobile_reset_request"
    rate = "5/hour"                      # same as the desktop reset


class MobileResetConfirmThrottle(AnonRateThrottle):
    scope = "mobile_reset_confirm"
    rate = "10/hour"                     # same as the desktop reset


RESET_COOLDOWN_SECONDS = 60
RESET_MAX_GUESSES = 5
RESET_MAX_SENT_PER_HOUR = 5
_DUMMY_HASH = "pbkdf2_sha256$870000$audity_dummy_reset$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
INVALID = ("invalid_code", "Invalid or expired reset code.")


def _off():
    if not getattr(settings, "MOBILE_API_ENABLED", False):
        return _error(Refusal(503, "mobile_disabled", "The phone app is switched off."))
    return None


def _body_value(data, name):
    value = data.get(name) if hasattr(data, "get") else None
    return value if isinstance(value, str) else None


class MobileResetRequestView(APIView):
    """POST /api/v1/mobile/auth/password-reset/  {email}  ->  always the same 200 reply.

    The code is made here but the email is sent by a background task, so a registered and an
    unregistered address take about the same time. Unknown addresses do a dummy password check."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MobileResetRequestThrottle]

    def post(self, request):
        from django.contrib.auth.hashers import check_password
        from apps.authentication.models import User

        blocked = _off()
        if blocked:
            return blocked
        email = _body_value(request.data, "email")
        if not email or not email.strip():
            return _error(Refusal(400, "missing_fields", "Your email is required."))
        email = email.lower().strip()
        user = User.objects.filter(email=email, is_active=True).first()
        if user is None:
            check_password("x", _DUMMY_HASH)
            return Response(GENERIC_RESET_REPLY)
        # at most 5 codes an hour and 60 seconds between codes for one address; only codes that are
        # really sent count (unknown addresses and skipped requests never move either clock)
        sent_key = f"mobile:reset_sent:{email}"
        if (cache.get(sent_key) or 0) >= RESET_MAX_SENT_PER_HOUR:
            return Response(GENERIC_RESET_REPLY)
        cooldown_key = f"mobile:reset_cooldown:{email}"
        if not cache.add(cooldown_key, 1, timeout=RESET_COOLDOWN_SECONDS):
            return Response(GENERIC_RESET_REPLY)
        try:
            self._send(user)
        except Exception:
            cache.delete(cooldown_key)                       # nothing was sent, so no cooldown
            logger.exception("mobile password reset request failed")
            return Response(GENERIC_RESET_REPLY)
        cache.add(sent_key, 0, timeout=3600)
        try:
            cache.incr(sent_key)
        except ValueError:
            cache.set(sent_key, 1, timeout=3600)
        return Response(GENERIC_RESET_REPLY)


    @staticmethod
    def _send(user):
        """Make the new code, queue the mail, and only THEN retire the older codes. If anything fails
        before the mail is queued, the new code is removed and the older ones keep working."""
        import hashlib
        import secrets
        from apps.authentication.models import PasswordResetOTP
        from .tasks import enqueue_email

        code = str(secrets.randbelow(900000) + 100000)
        fresh = PasswordResetOTP.objects.create(user=user, code_hash=hashlib.sha256(code.encode()).hexdigest())
        try:
            enqueue_email(
                user.email, "Your Audity password reset code",
                f"Hi {user.first_name},\n\nYour password reset code is: {code}\n\n"
                "This code expires in 15 minutes. If you did not ask for it, you can ignore this email.\n\n"
                "The Audity Team")
        except Exception:
            fresh.delete()
            raise
        PasswordResetOTP.objects.filter(user=user, used=False).exclude(pk=fresh.pk).update(used=True)


class MobileResetConfirmView(APIView):
    """POST /api/v1/mobile/auth/password-reset/confirm/  {email, code, new_password, confirm_password}

    Same rules as the desktop reset (single use, 15 minutes, 5 wrong guesses, 10+ characters), with
    an atomic guess counter. Success signs out every phone and the desktop."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MobileResetConfirmThrottle]

    def post(self, request):
        import hashlib
        import hmac
        from datetime import timedelta
        from django.utils import timezone
        from apps.authentication.models import OfflineVerifier, PasswordResetOTP, User
        from apps.authentication.views import _revoke_phone_sessions

        blocked = _off()
        if blocked:
            return blocked
        data = request.data
        email = _body_value(data, "email")
        new_password = _body_value(data, "new_password")
        confirm = _body_value(data, "confirm_password")
        code = data.get("code") if hasattr(data, "get") else None
        if isinstance(code, bool) or not isinstance(code, (str, int)):
            code = None
        code = str(code).strip() if code is not None else ""
        if not (email and code and new_password and confirm):
            return _error(Refusal(400, "missing_fields", "All fields are required."))
        if new_password != confirm:
            return _error(Refusal(400, "password_mismatch", "Passwords do not match."))
        if len(new_password) < 10:
            return _error(Refusal(400, "password_too_short", "Password must be at least 10 characters."))
        # Django's password rules, checked BEFORE the code, the same for every address, so the answer
        # never hints whether a code was right. (The "too like your name or email" rule is skipped
        # because it needs the account; length, common-password and all-numbers rules still apply.)
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            validate_password(new_password)
        except DjangoValidationError as exc:
            return _error(Refusal(400, "password_too_weak", " ".join(exc.messages)))
        user = User.objects.filter(email=email.lower().strip(), is_active=True).first()
        otp = (PasswordResetOTP.objects.filter(user=user, used=False).order_by("-created_at").first()
               if user else None)
        if otp is None:
            return _error(Refusal(400, *INVALID))
        key = f"mobile:reset_guesses:{otp.id}"
        cache.add(key, 0, timeout=900)
        try:
            guesses = cache.incr(key)                       # atomic: parallel guesses cannot undercount
        except ValueError:
            cache.set(key, 1, timeout=900)
            guesses = 1
        if guesses > RESET_MAX_GUESSES:
            PasswordResetOTP.objects.filter(pk=otp.pk).update(used=True)
            return _error(Refusal(400, *INVALID))
        fresh = timezone.now() <= otp.created_at + timedelta(minutes=15)
        right = fresh and hmac.compare_digest(hashlib.sha256(code.encode()).hexdigest(), otp.code_hash)
        if not right:
            if guesses >= RESET_MAX_GUESSES:
                PasswordResetOTP.objects.filter(pk=otp.pk).update(used=True)
            return _error(Refusal(400, *INVALID))
        if PasswordResetOTP.objects.filter(pk=otp.pk, used=False).update(used=True) != 1:
            return _error(Refusal(400, *INVALID))           # another request used it first
        cache.delete(key)
        user.set_password(new_password)
        user.token_version = (user.token_version or 0) + 1
        user.failed_login_attempts = 0
        user.locked_until = None
        user.save(update_fields=["password", "token_version", "failed_login_attempts", "locked_until"])
        _revoke_phone_sessions(user, "password_changed")
        try:
            OfflineVerifier.revoke_for_user(user)
        except Exception:
            logger.warning("offline verifier revoke failed", exc_info=True)
        return Response({"message": "Password reset successfully. You can now sign in."})


class DeleteAccountView(_PhoneView):
    """
    GET  /api/v1/mobile/account/delete/ : what deleting does (text, days, businesses you solely own).
    POST /api/v1/mobile/account/delete/ {password, mfa_code?, acknowledge_business_kept?}
    """

    def get(self, request):
        return Response({
            "retention_text": account.ACCOUNT_DELETION_RETENTION_TEXT,
            "grace_days": account.GRACE_DAYS,
            "needs_authenticator_code": bool(request.user.mfa_enabled),
            "needs_email_code": not request.user.mfa_enabled,
            "sole_owner_of": account.sole_owner_businesses(request.user),
        })

    def post(self, request):
        data = request.data
        if not hasattr(data, "get"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        ack = data.get("acknowledge_business_kept") in (True, "true", "True", 1, "1")
        try:
            row = account.request_deletion(
                request, request.user, data.get("password", ""), data.get("mfa_code", ""), ack,
                data.get("email_code", ""))
        except Refusal as exc:
            return _error(exc)
        if row is None:
            return Response({"code_sent": True, "code_minutes": account.CODE_MINUTES}, status=202)
        return Response({
            "requested": True, "scheduled_for": row.scheduled_for.isoformat(), "grace_days": account.GRACE_DAYS,
        })


class PlanStatusView(_PhoneView):
    """GET /api/v1/mobile/plan/ (X-Organisation-ID): plan name, state, end date. No prices, no upgrade."""

    def get(self, request):
        return Response(account.plan_status(request._request._mobile_org))


# ── owner/admin view of one person's phones (desktop token only; a phone pass is refused) ──

from django.utils import timezone  # noqa: E402
from rest_framework import status as http  # noqa: E402

from apps.core.models import AuditLog  # noqa: E402
from . import services  # noqa: E402
from .models import MobileSession  # noqa: E402
from .views import _AccessBase  # noqa: E402
from .views import _session_json  # noqa: E402


def _not_found():
    return Response({"error": {"code": "not_found", "message": "Not found.", "detail": None}},
                    status=http.HTTP_404_NOT_FOUND)


def _desk_session_json(session):
    out = _session_json(session, None)
    out.pop("is_this_phone", None)
    return out


class _PersonPhonesBase(_AccessBase):
    """The person must be an active member of THIS business (the header's business), else 404."""

    def person(self, request, pk):
        from apps.tenancy.models import Membership
        return (Membership.objects.filter(pk=pk, organisation=request.organisation, is_active=True)
                .select_related("user").first())

    @staticmethod
    def admin_may_not(request, target):
        """Same rule as the level endpoint: an admin cannot act on an owner or another admin."""
        actor = request._mobile_actor_membership
        if actor.role == "admin" and target.role in ("owner", "admin"):
            return _error(Refusal(403, "only_owner_can_change",
                                  "Only the owner can sign out the phones of an owner or admin."))
        return None

    @staticmethod
    def live_sessions(user):
        return MobileSession.objects.filter(
            user=user, state=MobileSession.State.ACTIVE, absolute_expires_at__gt=timezone.now())

    def record(self, request, target, what, extra):
        AuditLog.log(
            action=AuditLog.UPDATE, user=request.user, organisation=request.organisation,
            model_name="mobile/session", object_id=str(target.id), object_repr=what,
            changes={"for_user": str(target.user_id), **extra}, request=request,
            is_owner_action=(request._mobile_actor_membership.role == "owner"),
        )


class PersonSessionListView(_PersonPhonesBase):
    """GET /api/v1/mobile/access/<membership_id>/sessions/"""

    def get(self, request, pk):
        target = self.person(request, pk)
        if target is None:
            return _not_found()
        rows = self.live_sessions(target.user).order_by("-created_at")
        return Response({"results": [_desk_session_json(s) for s in rows]})


class PersonSessionDetailView(_PersonPhonesBase):
    """DELETE /api/v1/mobile/access/<membership_id>/sessions/<session_id>/"""

    def delete(self, request, pk, session_id):
        target = self.person(request, pk)
        if target is None:
            return _not_found()
        refused = self.admin_may_not(request, target)
        if refused:
            return refused
        session = self.live_sessions(target.user).filter(pk=session_id).first()
        if session is None:
            return _not_found()
        services.revoke_session(session, "owner_revoked")
        self.record(request, target, "phone signed out by owner or admin",
                    {"session": str(session.id), "platform": session.platform})
        return Response({"signed_out": True})


class PersonSessionRevokeAllView(_PersonPhonesBase):
    """POST /api/v1/mobile/access/<membership_id>/sessions/revoke-all/"""

    def post(self, request, pk):
        target = self.person(request, pk)
        if target is None:
            return _not_found()
        refused = self.admin_may_not(request, target)
        if refused:
            return refused
        count = services.revoke_all_for_user(target.user, "owner_revoked")
        self.record(request, target, "all phones signed out by owner or admin", {"count": count})
        return Response({"signed_out": count})
