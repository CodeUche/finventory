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

from apps.authentication.views import PasswordResetConfirmView, PasswordResetRequestView
from . import account
from .eligibility import Refusal
from .views import _PhoneView, _error

logger = logging.getLogger(__name__)

GENERIC_RESET_REPLY = {"message": "If that email is registered, a reset code has been sent."}
CODES_PER_EMAIL_PER_HOUR = 3


class MobileResetRequestThrottle(AnonRateThrottle):
    scope = "mobile_reset_request"
    rate = "20/hour"


class MobileResetConfirmThrottle(AnonRateThrottle):
    scope = "mobile_reset_confirm"
    rate = "30/hour"


def _off():
    if not getattr(settings, "MOBILE_API_ENABLED", False):
        return _error(Refusal(503, "mobile_disabled", "The phone app is switched off."))
    return None


class MobileResetRequestView(PasswordResetRequestView):
    """POST /api/v1/mobile/auth/password-reset/  {email}  ->  always the same 200 reply."""
    throttle_classes = [MobileResetRequestThrottle]

    def post(self, request):
        blocked = _off()
        if blocked:
            return blocked
        email = request.data.get("email") if hasattr(request.data, "get") else None
        if not isinstance(email, str) or not email.strip():
            return _error(Refusal(400, "missing_fields", "Your email is required."))
        key = f"mobile:reset_codes:{email.lower().strip()}"
        cache.add(key, 0, timeout=3600)
        try:
            sent = cache.incr(key)
        except ValueError:
            sent = 1
        if sent > CODES_PER_EMAIL_PER_HOUR:
            return Response(GENERIC_RESET_REPLY)            # looks the same; nothing is sent
        try:
            super().post(request)                             # never shows "mail failed" or "no such email"
        except Exception:
            logger.exception("mobile password reset request failed")
        return Response(GENERIC_RESET_REPLY)


class MobileResetConfirmView(PasswordResetConfirmView):
    """POST /api/v1/mobile/auth/password-reset/confirm/  {email, code, new_password, confirm_password}"""
    throttle_classes = [MobileResetConfirmThrottle]

    def post(self, request):
        blocked = _off()
        if blocked:
            return blocked
        data = request.data if hasattr(request.data, "get") else {}
        for name in ("email", "code", "new_password", "confirm_password"):
            if not isinstance(data.get(name), (str, int)) or isinstance(data.get(name), bool):
                return _error(Refusal(400, "missing_fields", "All fields are required."))
        return super().post(request)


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
            "sole_owner_of": account.sole_owner_businesses(request.user),
        })

    def post(self, request):
        data = request.data
        if not hasattr(data, "get"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        ack = data.get("acknowledge_business_kept") in (True, "true", "True", 1, "1")
        try:
            row = account.request_deletion(
                request, request.user, data.get("password", ""), data.get("mfa_code", ""), ack)
        except Refusal as exc:
            return _error(exc)
        return Response({
            "requested": True, "scheduled_for": row.scheduled_for.isoformat(), "grace_days": account.GRACE_DAYS,
        })


class PlanStatusView(_PhoneView):
    """GET /api/v1/mobile/plan/ (X-Organisation-ID): plan name, state, end date. No prices, no upgrade."""

    def get(self, request):
        return Response(account.plan_status(request._request._mobile_org))
