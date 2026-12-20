"""
Phone app endpoints, mounted at /api/v1/mobile/.

Phone account endpoints (sign-in, 2-step, refresh) take no pass. The rest of the phone's own
endpoints take a phone pass and are on the allow-list. The owner/admin level endpoints take a
normal web/desktop token ONLY: a phone pass can never change anyone's level.
"""

import logging

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework import status
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.backends import VersionedJWTAuthentication
from apps.core.models import AuditLog
from apps.core.permissions import IsVerified

from . import services
from .authentication import MobileAuthentication
from .eligibility import BLOCKED_ROLES, Refusal, all_memberships_for_display
from .models import MobileSession
from .throttles import MobileLoginThrottle, MobileMfaThrottle, MobileRefreshThrottle

logger = logging.getLogger(__name__)


def _error(refusal: Refusal):
    return Response(
        {"error": {"code": refusal.code, "message": refusal.message, "detail": None}},
        status=refusal.status,
    )


def _user_json(user):
    return {"id": str(user.id), "email": user.email, "first_name": user.first_name, "last_name": user.last_name}


def _businesses_json(user):
    out = []
    for membership, blocked in all_memberships_for_display(user):
        org = membership.organisation
        out.append({
            "id": str(org.id), "name": org.name, "currency": org.currency, "role": membership.role,
            "mobile_level": membership.mobile_level, "blocked": blocked,
        })
    return out


# ── phone sign-in (no pass) ───────────────────────────────────────────────────

class LoginView(APIView):
    """POST /api/v1/mobile/auth/login/  {email, password, device:{device_id, name, platform, app_version}}"""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MobileLoginThrottle]

    def post(self, request):
        if not isinstance(request.data, dict) and not hasattr(request.data, "keys"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        try:
            result = services.password_signin(
                request, request.data.get("email", ""), request.data.get("password", ""),
                request.data.get("device"),
            )
        except Refusal as exc:
            return _error(exc)
        if result.get("mfa_required"):
            return Response({"mfa_required": True, "mfa_token": result["mfa_token"]})
        return _signed_in(result)


class MfaVerifyView(APIView):
    """POST /api/v1/mobile/auth/mfa/verify/  {mfa_token, code, device}"""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MobileMfaThrottle]

    def post(self, request):
        if not hasattr(request.data, "keys"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        try:
            result = services.mfa_signin(
                request, request.data.get("mfa_token", ""), request.data.get("code", ""),
                request.data.get("device"),
            )
        except Refusal as exc:
            return _error(exc)
        return _signed_in(result)


def _signed_in(result):
    session = MobileSession.objects.select_related("user").get(pk=result["session_id"])
    return Response({
        "session_id": result["session_id"],
        "tokens": result["tokens"],
        "user": _user_json(session.user),
        "businesses": _businesses_json(session.user),
    })


class RefreshView(APIView):
    """POST /api/v1/mobile/auth/refresh/  {refresh}"""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MobileRefreshThrottle]

    def post(self, request):
        if not hasattr(request.data, "keys"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        try:
            tokens_ = services.refresh(request, request.data.get("refresh", ""))
        except Refusal as exc:
            return _error(exc)
        return Response({"tokens": tokens_})


# ── the phone's own endpoints (phone pass) ────────────────────────────────────

class _PhoneView(APIView):
    authentication_classes = [MobileAuthentication]
    permission_classes = [IsAuthenticated]


class LogoutView(_PhoneView):
    """POST /api/v1/mobile/auth/logout/ : sign this phone out."""

    def post(self, request):
        session = request.auth
        services.revoke_session(session, "user_signout")
        services.audit(request, request.user, "phone signed out",
                       {"session": str(session.id), "platform": session.platform}, action=AuditLog.LOGOUT)
        return Response({"signed_out": True})


class MeView(_PhoneView):
    """GET /api/v1/mobile/me/ : the person and their phone access in each business."""

    def get(self, request):
        return Response({"user": _user_json(request.user), "businesses": _businesses_json(request.user)})


def _session_json(session, current_id):
    return {
        "id": str(session.id), "device_name": session.device_name, "platform": session.platform,
        "app_version": session.app_version, "signed_in_at": session.created_at.isoformat(),
        "last_used_at": session.last_used_at.isoformat() if session.last_used_at else None,
        "is_this_phone": session.id == current_id,
    }


class SessionListView(_PhoneView):
    """GET /api/v1/mobile/sessions/ : my phones (no addresses)."""

    def get(self, request):
        rows = MobileSession.objects.filter(
            user=request.user, state=MobileSession.State.ACTIVE, absolute_expires_at__gt=timezone.now(),
        ).order_by("-created_at")
        return Response({"results": [_session_json(s, request.auth.id) for s in rows]})


class SessionDetailView(_PhoneView):
    """DELETE /api/v1/mobile/sessions/<id>/ : sign one of MY phones out. Someone else's id is a 404."""

    def delete(self, request, pk):
        session = MobileSession.objects.filter(pk=pk, user=request.user, state=MobileSession.State.ACTIVE).first()
        if session is None:
            return Response({"error": {"code": "not_found", "message": "Not found.", "detail": None}},
                            status=status.HTTP_404_NOT_FOUND)
        services.revoke_session(session, "user_signout")
        services.audit(request, request.user, "phone signed out by the person",
                       {"session": str(session.id), "platform": session.platform}, action=AuditLog.LOGOUT)
        return Response({"signed_out": True})


class SessionRevokeAllView(_PhoneView):
    """POST /api/v1/mobile/sessions/revoke-all/ : sign all my phones out (this one too)."""

    def post(self, request):
        count = services.revoke_all_for_user(request.user, "signout_all")
        services.audit(request, request.user, "all phones signed out", {"count": count},
                       action=AuditLog.LOGOUT)
        return Response({"signed_out": count})


# ── owner/admin control of each person's phone level (web and desktop only) ──

class IsOrgOwnerOrAdminMember(BasePermission):
    """A real, active owner or admin membership in the validated business. Platform staff do not
    pass on support access: changing who can use the phone is the business's own decision."""

    def has_permission(self, request, view):
        from apps.core.permissions import _get_or_resolve_org
        from apps.tenancy.models import Membership
        if not request.user or not request.user.is_authenticated:
            return False
        # No guessing: the business must be named in the header, never "the first one".
        if not request.META.get("HTTP_X_ORGANISATION_ID"):
            raise ValidationError({"error": "The X-Organisation-ID header is required."})
        org = _get_or_resolve_org(request)
        if org is None:
            return False
        membership = Membership.objects.filter(user=request.user, organisation=org, is_active=True).first()
        if membership is None or membership.role not in ("owner", "admin"):
            return False
        request._mobile_actor_membership = membership
        return True


class _AccessBase(APIView):
    # JWT only. A phone pass is not accepted here, so a stolen phone cannot raise its own level.
    authentication_classes = [VersionedJWTAuthentication]
    permission_classes = [IsAuthenticated, IsVerified, IsOrgOwnerOrAdminMember]


def _access_json(membership):
    return {
        "membership_id": str(membership.id), "user_id": str(membership.user_id),
        "name": membership.user.get_full_name(), "email": membership.user.email,
        "role": membership.role, "mobile_level": membership.mobile_level,
        "can_use_phone": membership.role not in BLOCKED_ROLES,
    }


class AccessListView(_AccessBase):
    """GET /api/v1/mobile/access/ : this business's people and their phone level."""

    def get(self, request):
        from apps.tenancy.models import Membership
        org = request.organisation
        rows = (Membership.objects.filter(organisation=org, is_active=True)
                .select_related("user").order_by("user__first_name", "user__email"))
        return Response({"results": [_access_json(m) for m in rows]})


class AccessDetailView(_AccessBase):
    """PATCH /api/v1/mobile/access/<membership_id>/  {mobile_level, password?, mfa_code?}"""

    def patch(self, request, pk):
        from apps.authentication.views import LOCKOUT_MINUTES, MAX_LOGIN_ATTEMPTS
        from apps.tenancy.models import Membership

        if not hasattr(request.data, "keys"):
            return _error(Refusal(400, "invalid_body", "The request body must be an object."))
        org = request.organisation
        actor = request._mobile_actor_membership
        target = (Membership.objects.filter(pk=pk, organisation=org, is_active=True)
                  .select_related("user").first())
        if target is None:
            return Response({"error": {"code": "not_found", "message": "Not found.", "detail": None}},
                            status=status.HTTP_404_NOT_FOUND)

        new_level = str(request.data.get("mobile_level", ""))
        if new_level not in Membership.MobileLevel.values:
            return _error(Refusal(400, "invalid_level", "mobile_level must be off, view or full."))
        if target.role in BLOCKED_ROLES and new_level != "off":
            return _error(Refusal(400, "role_cannot_use_phone", "This role cannot use the phone app."))
        if actor.role == "admin" and target.role in ("owner", "admin"):
            return _error(Refusal(403, "only_owner_can_change",
                                  "Only the owner can change the phone access of an owner or admin."))

        old_level = target.mobile_level
        rank = {"off": 0, "view": 1, "full": 2}
        if rank[new_level] > rank[old_level]:
            refusal = self._raise_checks(request, LOCKOUT_MINUTES, MAX_LOGIN_ATTEMPTS)
            if refusal is not None:
                return _error(refusal)

        if new_level != old_level:
            target.mobile_level = new_level
            target.save(update_fields=["mobile_level", "updated_at"])
            AuditLog.log(
                action=AuditLog.UPDATE, user=request.user, organisation=org,
                model_name="tenancy.Membership.mobile_level", object_id=str(target.id),
                object_repr=target.user.email,
                changes={"mobile_level": {"old": old_level, "new": new_level}, "for_user": str(target.user_id)},
                request=request, is_owner_action=(actor.role == "owner"),
            )
            self._tell_person(org, target, new_level)
        return Response(_access_json(target))

    @staticmethod
    def _raise_checks(request, lockout_minutes, max_attempts):
        """Raising a level needs the acting person's password (and a 2-step code if they have 2-step on).
        Wrong or right, 5 tries an hour per person; wrong passwords count toward the web lock."""
        user = request.user
        key = f"mobile:level_raise:{user.pk}"
        cache.add(key, 0, timeout=3600)
        try:
            tries = cache.incr(key)
        except ValueError:
            tries = 1
        if tries > settings.MOBILE_LEVEL_RAISE_PER_HOUR:
            return Refusal(429, "too_many_attempts", "Too many tries. Please wait an hour.")
        if user.is_locked:
            return Refusal(429, "account_locked", f"Too many failed attempts. Try again in {lockout_minutes} minutes.")
        password = str(request.data.get("password", ""))
        if not password or not user.check_password(password):
            services.record_failed_password(user)
            return Refusal(400, "wrong_password", "Your password is required to raise phone access.")
        if user.mfa_enabled and not services.check_second_factor(user, request.data.get("mfa_code", "")):
            return Refusal(400, "invalid_code", "A valid authenticator code is required.")
        return None

    @staticmethod
    def _tell_person(org, target, new_level):
        try:
            from apps.notifications.models import Notification
            from apps.notifications.services import notify
            notify(org, [target.user], category=Notification.Category.SYSTEM,
                   title="Your phone access was changed")
        except Exception:
            logger.warning("could not notify person of phone level change", exc_info=True)
