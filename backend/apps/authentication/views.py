"""Authentication views: register, login, logout, profile, email verification, MFA."""

import base64
import io
import logging
import os
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from django.contrib.auth import authenticate as django_authenticate
from apps.core.throttles import (
    CheckVerificationRateThrottle,
    LoginRateThrottle,
    MFAVerifyRateThrottle,
    OfflineVerifierRateThrottle,
    PasswordChangeRateThrottle,
    PasswordResetConfirmRateThrottle,
    PasswordResetRequestRateThrottle,
    PingRateThrottle,
    RegisterRateThrottle,
    ResendVerificationRateThrottle,
    TokenRefreshRateThrottle,
)
from apps.core.utils import get_client_ip

from .models import OfflineVerifier, PasswordResetOTP
from .serializers import (
    ChangePasswordSerializer,
    CustomTokenObtainPairSerializer,
    OfflineVerifierRequestSerializer,
    RegisterSerializer,
    UserProfileSerializer,
)

logger = logging.getLogger(__name__)
User = get_user_model()

# Security constants
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 10  # Industry best-practice: short lockout (10 min) discourages brute-force without locking users out for hours
VERIFICATION_MAX_AGE = 900         # 15 minutes
MFA_CHALLENGE_MAX_AGE = 300        # 5 minutes

# Distinct per-purpose salts for django.core.signing.TimestampSigner.
#
# All three tokens below sign nothing but a bare user pk. Without a salt,
# TimestampSigner() uses the SAME default salt ("django.core.signing.
# TimestampSigner") for every call site, so a token minted for one purpose
# unsigns cleanly as a token for either of the other two purposes — e.g. an
# emailed verify-email link (which leaks far more easily than an API
# response body: URL logging, link-prescanning mail gateways, browser
# history, Referer headers) could be replayed as a `polling_token` against
# CheckVerificationView to mint fresh JWTs for the account with no
# password, and CheckVerificationView's own 1800s max_age even outlives the
# verify-email token's stated 15-minute validity. Salting each signer with
# a distinct, purpose-specific string makes signatures from one call site
# fail verification at every other call site (BadSignature), closing the
# cross-endpoint replay without changing any token's own expiry or shape.
EMAIL_VERIFY_SALT = "auth.verify_email"
REGISTRATION_POLL_SALT = "auth.polling_token"
MFA_CHALLENGE_SALT = "auth.mfa_challenge"

# Per-account/per-code attempt caps (separate from the per-IP throttle
# classes above). A fixed-digit code only stays safe against a distributed
# or multi-IP guesser if something also counts wrong guesses against the
# account/code itself, not just the caller's IP.
MFA_MAX_ATTEMPTS = 5                       # wrong 2-step codes before the challenge is killed
PASSWORD_RESET_MAX_ATTEMPTS = 5            # wrong reset codes before the OTP is killed


def _mfa_attempts_key(user_pk) -> str:
    return f"auth:mfa_attempts:{user_pk}"


def _password_reset_attempts_key(otp_id) -> str:
    return f"auth:password_reset_attempts:{otp_id}"


def _revoke_phone_sessions(user, reason: str) -> None:
    """Sign every phone of this person out (password changed or reset, 2-step turned off)."""
    try:
        from apps.mobile.services import revoke_all_for_user
        revoke_all_for_user(user, reason)
    except Exception:
        logger.exception("could not revoke phone sessions for user=%s", user.pk)


def _issue_tokens(user):
    """Return {access, refresh} JWT strings for a user, with memberships claim."""
    refresh = RefreshToken.for_user(user)
    refresh["token_version"] = user.token_version
    # Use raw SQL with set_config inside atomic() to bypass RLS SENTINEL —
    # same pattern as CustomTokenObtainPairSerializer.get_token.
    memberships = {}
    try:
        from django.db import connection as _c, transaction as _t
        with _t.atomic():
            with _c.cursor() as _cur:
                _cur.execute(
                    "SELECT set_config('app.current_org_id', '00000000-0000-0000-0000-000000000000', TRUE)"
                )
                _cur.execute(
                    "SELECT set_config('app.current_user_id', %s, TRUE)",
                    [str(user.pk)],
                )
                _cur.execute(
                    "SELECT organisation_id, role FROM tenancy_membership"
                    " WHERE user_id = %s AND is_active = TRUE",
                    [str(user.pk)],
                )
                memberships = {str(r[0]): r[1] for r in _cur.fetchall()}
    except Exception as exc:
        logger.error("_issue_tokens membership query failed for user=%s: %s", user.pk, exc)
        # ORM fallback
        memberships = {
            str(m.organisation_id): m.role
            for m in user.memberships.filter(is_active=True)
        }
    refresh["memberships"] = memberships
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


def _get_user_organisations(user):
    """
    Return a list of organisation dicts for the login response.

    Two-step raw SQL inside ONE atomic() transaction so all set_config
    (transaction-local, TRUE) values persist across both queries:

      Step 1 — get org IDs from tenancy_membership using the SENTINEL +
               current_user_id pattern, which the membership_select RLS
               policy allows regardless of which migration variant is active.

      Step 2 — for each org ID, set current_org_id = org_id (not SENTINEL)
               then SELECT from tenancy_organisation. This matches ANY org_select
               policy variant (tenant_isolation, org_select) because we set the
               exact org ID before querying it.  If the org row is unexpectedly
               blocked (edge-case RLS state), a stub {id: org_id} is returned
               so the frontend can still authenticate.

    Keeping both steps in one atomic() block avoids the bug where the org-level
    query ran in a separate implicit transaction with current_org_id reset to
    the session-level SENTINEL, which caused the org_select policy to block all
    rows (SENTINEL != any real org UUID).
    """
    SENTINEL = "00000000-0000-0000-0000-000000000000"
    from django.db import connection as _conn, transaction as _tx

    org_ids = []
    _rls_bypassed = False

    # Attempt 1: bypass RLS (needs BYPASSRLS/superuser) — isolated atomic block.
    # On Railway this raises ProgrammingError; that's caught here without
    # poisoning the transaction state for Attempt 2.
    try:
        with _tx.atomic():
            with _conn.cursor() as _cur:
                _cur.execute("SET LOCAL row_security = OFF")
                _cur.execute(
                    "SELECT organisation_id FROM tenancy_membership"
                    " WHERE user_id = %s AND is_active = TRUE",
                    [str(user.pk)],
                )
                org_ids = [str(r[0]) for r in _cur.fetchall()]
                _rls_bypassed = True
                logger.info(
                    "_get_user_organisations: user=%s found %d org(s) (rls_bypassed)",
                    user.pk, len(org_ids),
                )
    except Exception as _rls_err:
        logger.debug(
            "_get_user_organisations: rls bypass unavailable for user=%s (%s), trying SENTINEL",
            user.pk, type(_rls_err).__name__,
        )

    # Attempt 2: SENTINEL GUC — fresh atomic block so Attempt 1 failure is gone.
    if not org_ids:
        try:
            with _tx.atomic():
                with _conn.cursor() as _cur:
                    _cur.execute(
                        "SELECT set_config('app.current_org_id', %s, TRUE)", [SENTINEL]
                    )
                    _cur.execute(
                        "SELECT set_config('app.current_user_id', %s, TRUE)", [str(user.pk)]
                    )
                    _cur.execute(
                        "SELECT organisation_id FROM tenancy_membership"
                        " WHERE user_id = %s AND is_active = TRUE",
                        [str(user.pk)],
                    )
                    org_ids = [str(r[0]) for r in _cur.fetchall()]
                    logger.info(
                        "_get_user_organisations: user=%s found %d org(s) (sentinel_guc)",
                        user.pk, len(org_ids),
                    )
        except Exception as _sentinel_err:
            logger.error(
                "_get_user_organisations: SENTINEL failed for user=%s: %s",
                user.pk, _sentinel_err,
            )

    # Attempt 3: ORM fallback — works on SQLite and when raw SQL is blocked.
    if not org_ids:
        try:
            from apps.tenancy.models import Membership as _M
            org_ids = [
                str(m.organisation_id)
                for m in _M.objects.filter(user=user, is_active=True)
            ]
            logger.info(
                "_get_user_organisations: ORM fallback found %d org(s) for user=%s",
                len(org_ids), user.pk,
            )
        except Exception as _orm_err:
            logger.error(
                "_get_user_organisations: ORM fallback failed for user=%s: %s",
                user.pk, _orm_err,
            )

    if not org_ids:
        return []

    # Step 2: fetch each org's detail row.
    # Try with RLS bypass first; fall back to per-org set_config; fall back to stub.
    orgs = []
    for org_id in org_ids:
        row = None
        # Sub-attempt A: RLS already bypassed above, or try bypass again per org.
        if _rls_bypassed:
            try:
                with _tx.atomic():
                    with _conn.cursor() as _cur:
                        _cur.execute("SET LOCAL row_security = OFF")
                        _cur.execute(
                            "SELECT id, name, slug, account_type, currency, country,"
                            " is_active, onboarding_completed, address, phone, tax_id,"
                            " invoice_template, receipt_template, receipt_footer_note"
                            " FROM tenancy_organisation"
                            " WHERE id = %s AND is_active = TRUE",
                            [org_id],
                        )
                        row = _cur.fetchone()
            except Exception:
                row = None

        # Sub-attempt B: set current_org_id = org_id (matches org_select policy).
        if row is None:
            try:
                with _tx.atomic():
                    with _conn.cursor() as _cur:
                        _cur.execute(
                            "SELECT set_config('app.current_org_id', %s, TRUE)", [org_id]
                        )
                        _cur.execute(
                            "SELECT set_config('app.current_user_id', %s, TRUE)",
                            [str(user.pk)],
                        )
                        _cur.execute(
                            "SELECT id, name, slug, account_type, currency, country,"
                            " is_active, onboarding_completed, address, phone, tax_id,"
                            " invoice_template, receipt_template, receipt_footer_note"
                            " FROM tenancy_organisation"
                            " WHERE id = %s AND is_active = TRUE",
                            [org_id],
                        )
                        row = _cur.fetchone()
            except Exception as _org_err:
                logger.warning(
                    "_get_user_organisations: org query failed for org=%s user=%s: %s",
                    org_id, user.pk, _org_err,
                )

        # Sub-attempt C: ORM fallback per org.
        if row is None:
            try:
                from apps.tenancy.models import Organisation as _Org
                _org_obj = _Org.objects.filter(id=org_id, is_active=True).first()
                if _org_obj:
                    orgs.append({
                        "id": str(_org_obj.id),
                        "name": _org_obj.name or "",
                        "slug": _org_obj.slug or "",
                        "account_type": getattr(_org_obj, "account_type", "") or "",
                        "currency": _org_obj.currency or "",
                        "country": getattr(_org_obj, "country", "") or "",
                        "is_active": bool(_org_obj.is_active),
                        "onboarding_completed": bool(_org_obj.onboarding_completed),
                        "address": getattr(_org_obj, "address", "") or "",
                        "phone": getattr(_org_obj, "phone", "") or "",
                        "tax_id": getattr(_org_obj, "tax_id", "") or "",
                        "invoice_template": getattr(_org_obj, "invoice_template", "") or "classic",
                        "receipt_template": getattr(_org_obj, "receipt_template", "") or "compact",
                        "receipt_footer_note": getattr(_org_obj, "receipt_footer_note", "") or "",
                    })
                    continue
            except Exception:
                pass
            # Final fallback: id-only stub so the frontend can still authenticate.
            logger.warning(
                "_get_user_organisations: org %s not visible for user=%s — returning stub",
                org_id, user.pk,
            )
            orgs.append({"id": org_id, "onboarding_completed": True})
            continue

        orgs.append({
            "id": str(row[0]),
            "name": row[1] or "",
            "slug": row[2] or "",
            "account_type": row[3] or "",
            "currency": row[4] or "",
            "country": row[5] or "",
            "is_active": bool(row[6]),
            "onboarding_completed": bool(row[7]),
            # Printed on thermal receipts. Without these the receipt header is
            # just the business name — the store copy of the org is all a
            # cashier screen has, and it is never re-fetched at print time.
            "address": row[8] or "",
            "phone": row[9] or "",
            "tax_id": row[10] or "",
            "invoice_template": row[11] or "classic",
            "receipt_template": row[12] or "compact",
            "receipt_footer_note": row[13] or "",
        })

    return orgs


def _augment_orgs_with_membership(user, orgs):
    """Attach each org's RBAC + plan snapshot to the org dicts.

    Consumed by the OFFLINE VERIFIER blob only. An offline grace session has no
    network, so without this snapshot the desktop sidebar can't know the user's
    role or module permissions and hides every module (memberRole stays null ⇒
    the sidebar's ``membershipLoading`` guard blanks it for EVERY user, not just
    superusers). Snapshotting role + permissions + plan here lets the offline
    session render the sidebar exactly as it would online.

    Best-effort: any failure leaves that field absent and the sidebar falls back
    to its online fetch once connectivity returns.
    """
    try:
        from apps.tenancy.models import Membership
        memberships = {
            str(m.organisation_id): m
            for m in Membership.objects.filter(
                user=user, is_active=True
            ).prefetch_related("module_permissions")
        }
    except Exception:
        memberships = {}

    for org in orgs:
        oid = str(org.get("id"))
        m = memberships.get(oid)
        if m is not None:
            org["role"] = m.role
            try:
                org["module_permissions"] = [
                    {"module": mp.module, "access_level": mp.access_level}
                    for mp in m.module_permissions.all()
                ]
            except Exception:
                org["module_permissions"] = []
        elif user.is_superuser:
            # Superusers get owner-level access even without a membership row.
            org["role"] = "owner"
            org["module_permissions"] = []
        else:
            org["role"] = None
            org["module_permissions"] = []

        # Plan snapshot — superusers are never plan-restricted (plan_modules
        # stays null). For everyone else, snapshot the active plan's module
        # allowlist so the offline sidebar's plan gate matches online.
        org["plan_modules"] = None
        org["plan_tax_engine"] = None
        org["plan_name"] = None
        org["subscription_expired"] = False
        if not user.is_superuser:
            try:
                from apps.tenancy.models import Organisation
                org_obj = Organisation.objects.filter(id=oid).first()
                sub = getattr(org_obj, "subscription", None) if org_obj else None
                if sub is not None:
                    feats = sub.plan.features or {}
                    org["plan_modules"] = feats.get("modules")
                    org["plan_tax_engine"] = feats.get("tax_engine")
                    org["plan_name"] = (sub.plan.name or "").lower() or None
                    org["subscription_expired"] = not sub.is_active
            except Exception:
                pass

    return orgs


def _get_user_identity(user):
    """User-level identity flags for the offline verifier blob.

    These live on the User row (no RLS), and the desktop sidebar / permission
    gates key off them — most importantly ``is_superuser``, without which a
    superuser's offline (or silently-resumed) session is treated as a
    permission-less sub-account and shown an empty sidebar.
    """
    try:
        has_partner = bool(
            hasattr(user, "partner_profile") and user.partner_profile.is_active
        )
    except Exception:
        has_partner = False
    return {
        "first_name": user.first_name or "",
        "last_name": user.last_name or "",
        "phone": getattr(user, "phone", "") or "",
        "is_superuser": bool(user.is_superuser),
        "is_staff": bool(user.is_staff),
        "is_sub_account": bool(getattr(user, "is_sub_account", False)),
        "has_partner_profile": has_partner,
    }


def _send_verification_email(user, request=None):
    """Sign the user's PK and email a time-limited verification link.

    The link points directly to the Django backend endpoint which returns
    a styled HTML page — works for desktop/mobile apps with no hosted frontend.
    """
    token = TimestampSigner(salt=EMAIL_VERIFY_SALT).sign(str(user.pk))
    if request is not None:
        link = request.build_absolute_uri(f"/api/v1/auth/verify-email/?token={token}")
    else:
        backend_url = getattr(settings, "BACKEND_URL", "http://localhost:8000")
        link = f"{backend_url}/api/v1/auth/verify-email/?token={token}"
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "info@auditytechnologies.com")
    name = user.first_name or user.email
    plain = (
        f"Hi {name},\n\n"
        f"Click the link below to verify your Audity email address.\n"
        f"This link expires in 15 minutes.\n\n"
        f"{link}\n\n"
        f"If you didn't create an Audity account you can safely ignore this email.\n\n"
        f"— The Audity Team"
    )
    html = f"""<!DOCTYPE html>
<html><body style="font-family:Arial,sans-serif;background:#f8fafc;margin:0;padding:32px;">
<div style="max-width:520px;margin:auto;background:#fff;border-radius:8px;padding:40px;box-shadow:0 2px 8px rgba(0,0,0,.08);">
  <h2 style="color:#1e293b;margin-top:0;">Verify your Audity account</h2>
  <p style="color:#475569;">Hi {name},</p>
  <p style="color:#475569;">Click the button below to verify your email address. This link expires in <strong>15 minutes</strong>.</p>
  <div style="text-align:center;margin:32px 0;">
    <a href="{link}" style="background:#6366f1;color:#fff;padding:14px 32px;border-radius:6px;text-decoration:none;font-weight:bold;display:inline-block;">Verify Email Address</a>
  </div>
  <p style="color:#94a3b8;font-size:13px;">If the button doesn't work, copy and paste this link into your browser:<br>
    <a href="{link}" style="color:#6366f1;word-break:break-all;">{link}</a>
  </p>
  <hr style="border:none;border-top:1px solid #e2e8f0;margin:24px 0;">
  <p style="color:#94a3b8;font-size:12px;">If you didn't create an Audity account you can safely ignore this email.</p>
</div>
</body></html>"""
    try:
        msg = EmailMultiAlternatives(
            subject="Verify your Audity account",
            body=plain,
            from_email=from_email,
            to=[user.email],
        )
        msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)
    except Exception as e:
        logger.error("Failed to send verification email to %s: %s", user.email, e)
        raise


def _audit_session_event(user, request, action) -> None:
    """Record a login/logout in the audit trail, scoped to the user's org(s).

    Owner-facing audit views filter by organisation, so an org-less row is
    invisible to them — attach one row per active membership (usually one).
    Pure superusers with no memberships get a single org-less row, which the
    platform-admin view can still see. Never raises.
    """
    try:
        from apps.core.models import AuditLog
        label = 'Signed in' if action == AuditLog.LOGIN else 'Signed out'
        memberships = list(
            user.memberships.filter(is_active=True).select_related('organisation')[:10]
        )
        if not memberships:
            AuditLog.log(action=action, user=user, organisation=None,
                         model_name='Session', object_id=str(user.id),
                         object_repr=label, request=request)
            return
        for m in memberships:
            org = m.organisation
            AuditLog.log(action=action, user=user, organisation=org,
                         model_name='Session', object_id=str(user.id),
                         object_repr=label, request=request,
                         is_owner_action=(org.owner_id == user.id))
    except Exception:
        logger.warning('session audit failed for %s', getattr(user, 'email', '?'), exc_info=True)


class RegisterView(APIView):
    """
    POST /api/v1/auth/register/

    Creates a new user and sends a verification email.
    The user must verify their email before they can log in.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [RegisterRateThrottle]

    def post(self, request):
        email = (request.data.get("email") or "").lower().strip()

        # Legal — acceptance of the current Terms / Privacy / DPA is mandatory to
        # register (clickwrap). The frontend blocks the button too; this enforces
        # it server-side so acceptance is always recorded. Accept JSON booleans
        # and truthy strings; treat "false"/"0"/missing as not accepted.
        _terms = request.data.get("terms_accepted")
        terms_accepted = _terms is True or str(_terms).strip().lower() in ("true", "1", "yes", "on")
        if not terms_accepted:
            return Response(
                {"error": {"code": "terms_required", "message": "You must accept the Terms & Conditions, Privacy Policy, and Data Processing Agreement to create an account."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Guard: reject immediately if a verified or active user already owns this email.
        # Only orphaned (unverified, no memberships) accounts are cleaned up to allow
        # the same person to retry a failed registration attempt.
        if email:
            try:
                existing = User.objects.get(email=email)
                has_orgs = existing.memberships.filter(is_active=True).exists()
                if existing.is_verified or has_orgs:
                    # Real account — do NOT delete, return clear error
                    return Response(
                        {"error": {"code": "email_taken", "message": "An account with this email address already exists. Please sign in or use a different email."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                # Orphaned unverified account with no orgs — safe to purge so the
                # user can retry registration (e.g. after a failed email delivery).
                existing.delete()
                logger.info("Deleted orphaned unverified user %s to allow re-registration", email)
            except User.DoesNotExist:
                pass

        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()  # is_verified=False by default

        # Record clickwrap acceptance of the current legal version.
        user.terms_accepted_version = settings.LEGAL_TERMS_VERSION
        user.terms_accepted_at = timezone.now()
        user.save(update_fields=["terms_accepted_version", "terms_accepted_at"])

        # Store referral code on user for post-verification linking
        referral_code = (request.data.get("referral_code") or "").strip().upper()
        if referral_code:
            user.referred_by_code = referral_code
            user.save(update_fields=["referred_by_code"])

        try:
            _send_verification_email(user, request)
        except Exception:
            # Email failed — delete the user so they can retry later
            user.delete()
            return Response(
                {"error": {"code": "email_failed", "message": "Could not send verification email. Please try again."}},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Issue a short-lived polling token tied to this registration session.
        # check-verification requires this token — prevents unauthenticated callers
        # from receiving JWT tokens for arbitrary verified users (CRIT-01).
        polling_token = TimestampSigner(salt=REGISTRATION_POLL_SALT).sign(str(user.pk))

        logger.info("New user registered (pending verification): %s from %s", user.email, get_client_ip(request))
        return Response(
            {
                "message": "Account created! Check your email to verify your address before signing in.",
                "polling_token": polling_token,
            },
            status=status.HTTP_201_CREATED,
        )


class AcceptTermsView(APIView):
    """
    POST /api/v1/auth/accept-terms/

    Records the current user's acceptance of the current legal version
    (Terms / Privacy / DPA). Used by the in-app re-acceptance gate when a user
    hasn't yet accepted the current version. Returns the updated profile.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        user.terms_accepted_version = settings.LEGAL_TERMS_VERSION
        user.terms_accepted_at = timezone.now()
        user.save(update_fields=["terms_accepted_version", "terms_accepted_at"])
        logger.info("User %s accepted legal terms version %s", user.email, settings.LEGAL_TERMS_VERSION)
        return Response(UserProfileSerializer(user, context={"request": request}).data)


class VerifyEmailView(APIView):
    """
    GET /api/v1/auth/verify-email/?token=<signed_token>

    Verifies a signed email token (15-minute expiry). Sets is_verified=True
    and returns JWT tokens so the user is logged in immediately.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        token = request.query_params.get("token", "")

        def _html(title, heading, body_html, success=True):
            color = "#16a34a" if success else "#dc2626"
            icon = "✅" if success else "❌"
            return HttpResponse(f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title} — Audity</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
         background:#0f172a;color:#e2e8f0;min-height:100vh;
         display:flex;align-items:center;justify-content:center;padding:24px}}
    .card{{background:#1e293b;border:1px solid #334155;border-radius:16px;
           padding:48px 40px;max-width:480px;width:100%;text-align:center;
           box-shadow:0 25px 50px rgba(0,0,0,.5)}}
    .logo{{font-size:22px;font-weight:700;color:#38bdf8;margin-bottom:32px;
           letter-spacing:-.5px}}
    .icon{{font-size:56px;margin-bottom:20px}}
    h1{{font-size:24px;font-weight:700;color:{color};margin-bottom:12px}}
    p{{color:#94a3b8;line-height:1.6;margin-bottom:8px}}
    .hint{{margin-top:28px;padding:16px;background:#0f172a;border-radius:10px;
           font-size:14px;color:#64748b}}
    .hint strong{{color:#94a3b8}}
  </style>
</head>
<body>
  <div class="card">
    <div class="logo">Audity</div>
    <div class="icon">{icon}</div>
    <h1>{heading}</h1>
    {body_html}
    <div class="hint"><strong>What's next?</strong><br>Open the Audity desktop app and log in with your email and password.</div>
  </div>
</body>
</html>""", content_type="text/html")

        if not token:
            return _html("Error", "Missing Token",
                         "<p>No verification token was provided.</p>", success=False)

        try:
            user_pk = TimestampSigner(salt=EMAIL_VERIFY_SALT).unsign(token, max_age=VERIFICATION_MAX_AGE)
        except SignatureExpired:
            return _html("Link Expired", "Verification Link Expired",
                         "<p>This link has expired (valid for 15 minutes).</p>"
                         "<p>Open Audity and use <strong>Resend verification email</strong> to get a new link.</p>",
                         success=False)
        except BadSignature:
            return _html("Invalid Link", "Invalid Verification Link",
                         "<p>This link is invalid or has already been used.</p>", success=False)

        try:
            user = User.objects.get(pk=user_pk)
        except User.DoesNotExist:
            return _html("Invalid Link", "Invalid Verification Link",
                         "<p>This link is invalid.</p>", success=False)

        if not user.is_verified:
            user.is_verified = True
            user.save(update_fields=["is_verified"])
            logger.info("Email verified for user: %s", user.email)

        return _html(
            "Email Verified",
            "Email Verified!",
            f"<p>Your account for <strong>{user.email}</strong> is now active.</p>"
            f"<p style='margin-top:12px;'>The Audity app will automatically take you to the next step.</p>"
            f"<p style='margin-top:8px;font-size:13px;color:#64748b;'>You can close this browser tab and return to Audity.</p>"
            f"<script>setTimeout(function(){{window.close();}}, 4000);</script>",
        )


class ResendVerificationView(APIView):
    """
    POST /api/v1/auth/resend-verification/
    Body: { "email": "..." }

    Resends the verification email. Always returns 200 to avoid email enumeration.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ResendVerificationRateThrottle]

    def post(self, request):
        email = (request.data.get("email") or "").lower().strip()
        try:
            user = User.objects.get(email=email, is_active=True, is_verified=False)
            _send_verification_email(user, request)
            logger.info("Verification email resent to: %s", email)
        except User.DoesNotExist:
            pass  # Don't reveal whether the email exists or is already verified
        except Exception as e:
            logger.error("Failed to resend verification email to %s: %s", email, e)

        return Response({"message": "If that email is registered and unverified, a new verification link has been sent."})


class CheckVerificationView(APIView):
    """
    POST /api/v1/auth/check-verification/
    Body: { "email": "user@example.com" }

    Lightweight polling endpoint for the "Check your email" screen.
    The app calls this every 5 seconds; when is_verified flips to True
    (user clicked the email link), we issue fresh JWTs so the app can
    log the user in immediately without requiring manual sign-in.

    Returns consistent shape to avoid email enumeration timing attacks.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CheckVerificationRateThrottle]

    def post(self, request):
        email = (request.data.get("email") or "").lower().strip()
        polling_token = request.data.get("polling_token", "")

        if not email:
            return Response({"verified": False})

        # Require a valid polling token issued at registration time.
        # Without this, any caller who knows a victim's email could receive
        # their JWT tokens (CRIT-01 auth bypass).
        if not polling_token:
            return Response(
                {"error": {"code": "missing_polling_token", "message": "polling_token is required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify the token and extract the user PK (max 30 min — enough to check email)
        try:
            token_pk = TimestampSigner(salt=REGISTRATION_POLL_SALT).unsign(polling_token, max_age=1800)
        except SignatureExpired:
            return Response(
                {"error": {"code": "polling_token_expired", "message": "Registration session expired. Please register again."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except BadSignature:
            return Response(
                {"error": {"code": "invalid_polling_token", "message": "Invalid polling token."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.get(email=email, is_active=True)
        except User.DoesNotExist:
            return Response({"verified": False})

        # Ensure the token belongs to the same user as the email
        if str(user.pk) != str(token_pk):
            return Response(
                {"error": {"code": "invalid_polling_token", "message": "Invalid polling token."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.is_verified:
            return Response({"verified": False})

        # Verified — issue tokens so the app can auto-login
        tokens = _issue_tokens(user)
        return Response({
            "verified": True,
            "user": UserProfileSerializer(user, context={"request": request}).data,
            "tokens": tokens,
        })


class LoginView(TokenObtainPairView):
    """
    POST /api/v1/auth/login/

    Returns access + refresh JWT with embedded tenant/role claims.
    - Enforces email verification (HTTP 403 with code=email_not_verified)
    - Enforces account lockout after MAX_LOGIN_ATTEMPTS failures.
    - If MFA is enabled, returns mfa_required=true with a short-lived challenge token.
    - Tracks last login IP for security auditing.
    """

    authentication_classes = []   # stale Bearer tokens must not block login
    serializer_class = CustomTokenObtainPairSerializer
    throttle_classes = [LoginRateThrottle]

    def post(self, request, *args, **kwargs):
        email = request.data.get("email", "").lower().strip()
        ip = get_client_ip(request)

        # Phase 1: check lockout BEFORE attempting authentication
        # Use a generic message to avoid confirming that an account exists
        # (prevents email enumeration via lockout response timing/content).
        try:
            user = User.objects.get(email=email)
            if user.is_locked:
                logger.warning("Blocked locked login attempt: %s from %s", email, ip)
                return Response(
                    {
                        "error": {
                            "code": "account_locked",
                            "message": f"Too many failed attempts. Please try again in {LOCKOUT_MINUTES} minutes.",
                        }
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
        except User.DoesNotExist:
            pass  # Unknown email — let super() return the standard 401
        except Exception as _phase1_err:
            # Catch DB-level errors (e.g. missing column from unapplied migration).
            # Log and skip the lockout check — Phase 2 authentication will fail
            # with the correct error if credentials are wrong.
            logger.error("Phase-1 user lookup failed for %s: %s", email, _phase1_err)

        # Phase 2: attempt authentication via SimpleJWT
        auth_exception = None
        try:
            response = super().post(request, *args, **kwargs)
        except Exception as exc:
            auth_exception = exc
            response = None

        auth_succeeded = response is not None and response.status_code == 200

        # Phase 3: post-auth bookkeeping
        try:
            user = User.objects.get(email=email)
            if auth_succeeded:
                # Clear failure counter first
                user.last_login_ip = ip
                user.failed_login_attempts = 0
                user.locked_until = None
                user.save(update_fields=["last_login_ip", "failed_login_attempts", "locked_until"])
                logger.info("User authenticated: %s from %s", email, ip)

                # Block unverified users — they must click the email link
                if not user.is_verified:
                    logger.warning("Blocked unverified login: %s", email)
                    return Response(
                        {
                            "error": {
                                "code": "email_not_verified",
                                "message": "Please verify your email address before signing in.",
                            }
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

                # Block sub-accounts — they must use /auth/staff-login/
                if user.is_sub_account:
                    return Response(
                        {"error": {"code": "use_staff_login", "message": "Team member accounts must sign in using the staff login page."}},
                        status=status.HTTP_403_FORBIDDEN,
                    )

                # If MFA is enabled, issue a short-lived challenge token instead of JWT
                if user.mfa_enabled:
                    mfa_token = TimestampSigner(salt=MFA_CHALLENGE_SALT).sign(str(user.pk))
                    logger.info("MFA challenge issued for: %s", email)
                    return Response({"mfa_required": True, "mfa_token": mfa_token})

                # Normal login — attach full user profile + organisations
                response.data["user"] = UserProfileSerializer(user).data

                # Prefer reading org IDs straight from the JWT that was just
                # issued by super().post() — this entirely avoids a second DB
                # round-trip and is immune to any RLS / pgBouncer issues.
                # The JWT memberships were already written by get_token() which
                # has its own raw-SQL + set_config pattern.  If the JWT has no
                # memberships (get_token raw SQL also failed), we fall back to
                # the two-step _get_user_organisations() which tries harder.
                _jwt_orgs = []
                try:
                    import base64 as _b64, json as _json
                    _access = response.data.get("access", "")
                    _payload_b64 = _access.split(".")[1]
                    _payload_b64 += "=" * (4 - len(_payload_b64) % 4)
                    _payload = _json.loads(_b64.b64decode(_payload_b64).decode())
                    _memberships = _payload.get("memberships") or {}
                    _jwt_org_ids = list(_memberships.keys())
                    if _jwt_org_ids:
                        # Return lightweight stubs — the frontend only needs org.id
                        # to set X-Organisation-ID; AppLayout fetches the full object.
                        _jwt_orgs = [{"id": oid, "onboarding_completed": True}
                                     for oid in _jwt_org_ids]
                        logger.info(
                            "LoginView: JWT shortcut returned %d org stub(s) for user=%s",
                            len(_jwt_orgs), user.pk,
                        )
                except Exception as _je:
                    logger.warning("LoginView: JWT decode failed (%s), using DB path", _je)

                response.data["organisations"] = _jwt_orgs or _get_user_organisations(user)
                from apps.core.models import AuditLog as _AL
                _audit_session_event(user, request, _AL.LOGIN)
            else:
                # Failure — increment counter, lock if threshold reached
                user.failed_login_attempts += 1
                if user.failed_login_attempts >= MAX_LOGIN_ATTEMPTS:
                    user.locked_until = timezone.now() + timedelta(minutes=LOCKOUT_MINUTES)
                    logger.warning(
                        "Account locked after %d failures: %s from %s",
                        user.failed_login_attempts,
                        email,
                        ip,
                    )
                user.save(update_fields=["failed_login_attempts", "locked_until"])
        except User.DoesNotExist:
            pass
        except Exception as _phase3_err:
            logger.error("Phase-3 bookkeeping failed for %s: %s", email, _phase3_err)

        if auth_exception is not None:
            if isinstance(auth_exception, APIException):
                # DRF exception (wrong credentials, invalid token, etc.) — re-raise
                # so the standard exception handler converts it to a proper 401/403.
                raise auth_exception
            # Non-DRF exception: DB schema error (missing column from unapplied
            # migration), network failure, import error, etc.  Returning a raw 500
            # shows users a confusing "unexpected error" message.  Return 503 so
            # the client retries and Railway logs show the real stacktrace.
            logger.error(
                "Authentication system error for %s: %s",
                email, auth_exception, exc_info=True,
            )
            return Response(
                {
                    "error": {
                        "code": "auth_unavailable",
                        "message": (
                            "Authentication is temporarily unavailable. "
                            "Please try again in a moment."
                        ),
                    }
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return response


# ─── MFA Views ────────────────────────────────────────────────────────────────

def _generate_backup_codes():
    """Generate 8 random one-time backup codes."""
    return [os.urandom(5).hex() for _ in range(8)]


def _hash_code(code: str) -> str:
    from django.contrib.auth.hashers import make_password
    # No salt arg — Django auto-generates a unique random salt per call,
    # preventing precomputed rainbow-table attacks on backup codes.
    return make_password(code, hasher="pbkdf2_sha256")


def _check_code(plain: str, stored_hash: str) -> bool:
    from django.contrib.auth.hashers import check_password
    return check_password(plain, stored_hash)


class MFASetupView(APIView):
    """
    POST /api/v1/auth/mfa/setup/

    Generates a TOTP secret and returns a QR code data URL.
    The secret is stored as pending until confirmed.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        import pyotp
        import qrcode
        user = request.user
        secret = pyotp.random_base32()
        user.mfa_secret_pending = secret
        user.save(update_fields=["mfa_secret_pending"])

        totp = pyotp.TOTP(secret)
        provisioning_uri = totp.provisioning_uri(
            name=user.email,
            issuer_name="Audity",
        )

        # Generate QR code as base64 PNG data URL
        qr = qrcode.QRCode(box_size=6, border=2)
        qr.add_data(provisioning_uri)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        qr_data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        return Response({"provisioning_uri": provisioning_uri, "qr_data_url": qr_data_url})


class MFAConfirmSetupView(APIView):
    """
    POST /api/v1/auth/mfa/confirm-setup/
    Body: { "code": "123456" }

    Confirms the TOTP setup by verifying the first code.
    Returns one-time backup codes (shown only once).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        import pyotp
        user = request.user
        code = str(request.data.get("code", "")).strip()

        if not user.mfa_secret_pending:
            return Response(
                {"error": {"code": "no_pending_setup", "message": "No pending MFA setup. Please start setup first."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        totp = pyotp.TOTP(user.mfa_secret_pending)
        if not totp.verify(code, valid_window=1):
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid authenticator code. Please try again."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Generate backup codes
        plain_codes = _generate_backup_codes()
        hashed_codes = [_hash_code(c) for c in plain_codes]

        user.mfa_secret = user.mfa_secret_pending
        user.mfa_secret_pending = ""
        user.mfa_enabled = True
        user.mfa_backup_codes = hashed_codes
        user.save(update_fields=["mfa_secret", "mfa_secret_pending", "mfa_enabled", "mfa_backup_codes"])

        logger.info("MFA enabled for user: %s", user.email)
        # Backup codes are returned ONCE at enable-time over HTTPS.
        # They are never stored in plain text — only hashed copies are kept.
        # The frontend must prompt the user to save these immediately.
        return Response({
            "message": "MFA enabled successfully. Save your backup codes — they will not be shown again.",
            "backup_codes": plain_codes,
            "backup_codes_warning": "Store these codes in a safe place. Each can only be used once.",
        })


class MFAVerifyView(APIView):
    """
    POST /api/v1/auth/mfa/verify/
    Body: { "mfa_token": "...", "code": "123456" }

    Completes MFA login. Verifies the TOTP code (or a backup code)
    and returns full JWT tokens.
    """
    # No authentication_classes: a stale Bearer token in the request header
    # must NOT cause DRF to reject this endpoint before the view runs.
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MFAVerifyRateThrottle]

    def post(self, request):
        import pyotp
        mfa_token = request.data.get("mfa_token", "")
        code = str(request.data.get("code", "")).strip()

        if not mfa_token or not code:
            return Response(
                {"error": {"code": "missing_fields", "message": "mfa_token and code are required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_pk = TimestampSigner(salt=MFA_CHALLENGE_SALT).unsign(mfa_token, max_age=MFA_CHALLENGE_MAX_AGE)
        except SignatureExpired:
            return Response(
                {"error": {"code": "token_expired", "message": "MFA session expired. Please log in again."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except BadSignature:
            return Response(
                {"error": {"code": "invalid_token", "message": "Invalid MFA token."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.get(pk=user_pk, is_active=True)
        except User.DoesNotExist:
            return Response(
                {"error": {"code": "invalid_token", "message": "Invalid MFA token."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Per-account attempt cap — independent of MFAVerifyRateThrottle, which
        # only limits requests per IP. Without this, a guesser spread across
        # many IPs (or simply allowed through a shared/NAT'd IP) could brute
        # force a 6-digit TOTP code at the per-IP rate indefinitely. Caps at
        # MFA_MAX_ATTEMPTS wrong guesses within the challenge window; the
        # window-length TTL means it self-clears once the mfa_token itself
        # would have expired anyway.
        attempts_key = _mfa_attempts_key(user.pk)
        if cache.get(attempts_key, 0) >= MFA_MAX_ATTEMPTS:
            return Response(
                {"error": {"code": "too_many_attempts", "message": "Too many incorrect codes. Please wait 5 minutes, then sign in again."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Try TOTP first
        totp = pyotp.TOTP(user.mfa_secret)
        if totp.verify(code, valid_window=1):
            logger.info("MFA TOTP verified for: %s", user.email)
            cache.delete(attempts_key)
            from apps.core.models import AuditLog as _AL
            _audit_session_event(user, request, _AL.LOGIN)
            payload = {
                "user": UserProfileSerializer(user).data,
                "tokens": _issue_tokens(user),
                "organisations": _get_user_organisations(user),
            }
            if user.is_sub_account:
                payload["membership"] = _staff_membership_payload(user)
            return Response(payload)

        # Try backup codes — locked transaction prevents two simultaneous requests
        # from consuming the same code (race condition / replay).
        from django.db import transaction as _tx
        with _tx.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            backup_codes = list(user.mfa_backup_codes or [])
            for stored_hash in backup_codes:
                if _check_code(code, stored_hash):
                    backup_codes.remove(stored_hash)
                    user.mfa_backup_codes = backup_codes
                    user.save(update_fields=["mfa_backup_codes"])
                    cache.delete(attempts_key)
                    logger.info("MFA backup code used for: %s (%d remaining)", user.email, len(backup_codes))
                    payload = {
                        "user": UserProfileSerializer(user).data,
                        "tokens": _issue_tokens(user),
                        "organisations": _get_user_organisations(user),
                        "backup_code_used": True,
                        "backup_codes_remaining": len(backup_codes),
                    }
                    if user.is_sub_account:
                        payload["membership"] = _staff_membership_payload(user)
                    return Response(payload)

        cache.set(attempts_key, cache.get(attempts_key, 0) + 1, timeout=MFA_CHALLENGE_MAX_AGE)
        return Response(
            {"error": {"code": "invalid_code", "message": "Invalid authenticator code."}},
            status=status.HTTP_400_BAD_REQUEST,
        )


class PingView(APIView):
    """Lightweight connectivity probe used by the Tauri offline-detection probe."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [PingRateThrottle]

    def get(self, _request):
        return Response({"ok": True})


class OrgDebugView(APIView):
    """
    Diagnostic endpoint — returns what org-related headers/params this request
    carried, so the desktop client can verify the X-Organisation-ID is arriving.

    Only available in DEBUG mode. Returns 404 in production.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.conf import settings
        if not settings.DEBUG:
            from rest_framework.exceptions import NotFound
            raise NotFound()
        from apps.tenancy.middleware import HEADER_NAME, QUERY_PARAM
        org_header = request.META.get(HEADER_NAME) or None
        org_param = request.GET.get(QUERY_PARAM) or None
        raw_org_id = getattr(request, "_raw_org_id", "ATTR_MISSING")
        return Response({
            "org_header": org_header,
            "org_param": org_param,
            "raw_org_id": raw_org_id,
            "user_id": str(request.user.pk),
            "is_authenticated": request.user.is_authenticated,
            "header_name_checked": HEADER_NAME,
        })


class MFADisableView(APIView):
    """
    POST /api/v1/auth/mfa/disable/
    Body: { "code": "123456" }

    Disables MFA after verifying the current TOTP code (or a backup code).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        import pyotp
        user = request.user
        code = str(request.data.get("code", "")).strip()
        current_password = str(request.data.get("current_password", "")).strip()

        if not user.mfa_enabled:
            return Response(
                {"error": {"code": "mfa_not_enabled", "message": "MFA is not currently enabled."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Require current password as first factor before disabling second factor
        if not current_password or not user.check_password(current_password):
            return Response(
                {"error": {"code": "invalid_password", "message": "Current password is required to disable MFA."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify TOTP or backup code before disabling
        totp = pyotp.TOTP(user.mfa_secret)
        backup_codes = list(user.mfa_backup_codes or [])
        valid = totp.verify(code, valid_window=1) or any(
            _check_code(code, h) for h in backup_codes
        )

        if not valid:
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid authenticator code."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.mfa_enabled = False
        user.mfa_secret = ""
        user.mfa_secret_pending = ""
        user.mfa_backup_codes = []
        user.save(update_fields=["mfa_enabled", "mfa_secret", "mfa_secret_pending", "mfa_backup_codes"])
        _revoke_phone_sessions(user, "mfa_disabled")
        logger.info("MFA disabled for user: %s", user.email)
        return Response({"message": "MFA disabled successfully."})


# ─── Offline re-authentication (desktop) ──────────────────────────────────────────────

class OfflineVerifierView(APIView):
    """
    POST   /api/v1/auth/offline-verifier/  — issue (or rotate) the verifier
    DELETE /api/v1/auth/offline-verifier/  — revoke it (idempotent)

    Enables offline re-authentication for the Tauri desktop app: the client
    calls POST right after a successful online login, stores the returned
    PBKDF2 verifier encrypted on-device, and can then check a typed password
    against it while offline to grant a limited "offline grace session".

    Security:
      - Requires a valid (15-minute) access token AND the account password in
        the body — a stolen access token alone cannot mint a verifier.
      - Password attempts through this endpoint are rate-limited to 5/hour
        per user (OfflineVerifierRateThrottle), so it cannot be used as a
        password-guessing oracle.
      - The derived hash uses its own random salt and is never persisted
        server-side — only issuance metadata (expiry, token_version snapshot)
        is stored for the status/revocation checks.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [OfflineVerifierRateThrottle]

    def post(self, request):
        serializer = OfflineVerifierRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        # Re-prove the credential right now — same rationale as MFADisableView:
        # holding a session must not be enough for a security-sensitive action.
        if not user.check_password(serializer.validated_data["password"]):
            return Response(
                {"error": {"code": "invalid_password", "message": "Password is incorrect."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        record, secret_payload = OfflineVerifier.issue(
            user,
            serializer.validated_data["password"],
            serializer.validated_data.get("device_label", ""),
        )
        logger.info("Offline verifier issued for user: %s from %s", user.email, get_client_ip(request))

        # The salt + hash appear ONLY in this response — they are not stored,
        # so a lost response cannot be re-fetched; the client must re-issue.
        return Response({
            "verifier": {
                **secret_payload,
                "user_id": str(user.pk),
                "email": user.email,
                # Identity flags so the offline sidebar / permission gates work
                # without a network call (esp. is_superuser — otherwise a
                # superuser's offline session shows an empty sidebar).
                **_get_user_identity(user),
                "mfa_enabled": user.mfa_enabled,
                "token_version": user.token_version or 0,
                "issued_at": record.issued_at.isoformat(),
                "expires_at": record.expires_at.isoformat(),
                # Org snapshot (tenant context + per-org role, permissions, and
                # plan) so the offline grace session renders the sidebar with
                # correct RBAC for every user type, not just superusers.
                "organisations": _augment_orgs_with_membership(
                    user, _get_user_organisations(user)
                ),
            }
        })

    def delete(self, request):
        revoked = OfflineVerifier.revoke_for_user(request.user)
        if revoked:
            logger.info("Offline verifier revoked for user: %s", request.user.email)
        return Response({"message": "Offline verifier revoked.", "revoked": bool(revoked)})


class OfflineVerifierStatusView(APIView):
    """
    GET /api/v1/auth/offline-verifier/status/

    Called by the desktop client on reconnect to decide whether its locally
    cached verifier is still trustworthy.  Returns the server's current
    token_version so the client can also compare it against the version
    embedded in its cached verifier (a mismatch means the password changed
    on another device while this one was offline — the client must purge
    the verifier and force a fresh online login).
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        base = {"token_version": user.token_version or 0}
        # Query the table directly rather than via the reverse one-to-one
        # accessor: revoke/rotate use queryset .update()/.delete(), which the
        # per-instance relation cache would not see.
        verifier = OfflineVerifier.objects.filter(user=user).first()
        if verifier is None:
            return Response({
                **base,
                "active": False,
                "reason": "not_issued",
                "issued_at": None,
                "expires_at": None,
            })
        return Response({
            **base,
            "active": verifier.is_active,
            "reason": verifier.inactive_reason(),
            "issued_at": verifier.issued_at.isoformat(),
            "expires_at": verifier.expires_at.isoformat(),
        })


# ─── Standard views (unchanged) ───────────────────────────────────────────────

class LogoutView(APIView):
    """
    POST /api/v1/auth/logout/

    Blacklists the refresh token, effectively invalidating the session.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get("refresh")
        if not refresh_token:
            return Response(
                {"error": {"code": "missing_token", "message": "Refresh token is required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
            logger.info("User logged out: %s", request.user.email)
        except Exception as e:
            logger.warning("Logout error for %s: %s", request.user.email, e)
        from apps.core.models import AuditLog as _AL
        _audit_session_event(request.user, request, _AL.LOGOUT)
        return Response({"message": "Logged out successfully."})


class UserProfileView(APIView):
    """GET/PATCH /api/v1/auth/profile/"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(UserProfileSerializer(request.user).data)

    def patch(self, request):
        serializer = UserProfileSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class UploadAvatarView(APIView):
    """
    POST /api/v1/auth/upload_avatar/
    Body: raw image binary.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.core.files.base import ContentFile
        from apps.core.validators import sniff_image_bytes

        _MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 MB
        body = request.body
        if not body:
            return Response({"error": {"message": "No file data received."}}, status=status.HTTP_400_BAD_REQUEST)
        if len(body) > _MAX_AVATAR_BYTES:
            return Response({"error": {"message": "File too large. Maximum size is 5 MB."}}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        detected_mime = sniff_image_bytes(body[:261])
        if detected_mime is None:
            return Response({"error": {"message": "File is not a valid image."}}, status=status.HTTP_400_BAD_REQUEST)
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(detected_mime, ".jpg")
        user = request.user
        if user.avatar:
            user.avatar.delete(save=False)
        user.avatar.save(f"avatar_{user.id}{ext}", ContentFile(body), save=True)
        return Response(UserProfileSerializer(user, context={"request": request}).data)


class ChangePasswordView(APIView):
    """POST /api/v1/auth/change-password/"""

    permission_classes = [IsAuthenticated]
    throttle_classes = [PasswordChangeRateThrottle]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        if not user.check_password(serializer.validated_data["current_password"]):
            return Response(
                {"error": {"code": "wrong_password", "message": "Current password is incorrect."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(serializer.validated_data["new_password"])
        user.token_version = (user.token_version or 0) + 1
        update_fields = ["password", "token_version"]
        if user.must_change_password:
            user.must_change_password = False
            update_fields.append("must_change_password")
        user.save(update_fields=update_fields)
        _revoke_phone_sessions(user, "password_changed")

        # Invalidate any offline verifier.  The token_version bump above is the
        # primary invalidation signal (the verifier snapshots it at issuance);
        # the explicit revoke is belt-and-braces so the status endpoint reports
        # a definitive reason even before the client compares versions.
        try:
            OfflineVerifier.revoke_for_user(user)
        except Exception as _ov_err:
            logger.warning("Offline verifier revoke failed for %s: %s", user.email, _ov_err)

        logger.info("Password changed for user: %s", user.email)
        return Response({"message": "Password changed successfully. Please log in again."})


class TokenRefreshCustomView(TokenRefreshView):
    """POST /api/v1/auth/token/refresh/ — Standard JWT refresh."""
    throttle_classes = [TokenRefreshRateThrottle]


class PasswordResetRequestView(APIView):
    """
    POST /api/v1/auth/password-reset/
    Body: { "email": "user@example.com" }
    """

    authentication_classes = []   # expired tokens must not block this public endpoint
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRequestRateThrottle]

    def post(self, request):
        email = request.data.get("email", "").lower().strip()
        _DUMMY_HASH = 'pbkdf2_sha256$870000$audity_dummy_reset$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='
        try:
            user = User.objects.get(email=email, is_active=True)
        except User.DoesNotExist:
            # Constant-time dummy work so response time doesn't reveal whether email exists
            from django.contrib.auth.hashers import check_password as _cp
            _cp('x', _DUMMY_HASH)
            return Response({"message": "If that email is registered, a reset code has been sent."})

        code = PasswordResetOTP.generate(user)
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com")

        try:
            plain = (
                f"Hi {user.first_name},\n\n"
                f"Your password reset code is: {code}\n\n"
                f"This code expires in 15 minutes. If you didn't request a reset, "
                f"you can safely ignore this email.\n\n"
                f"— The Audity Team"
            )
            html = (
                f"<p>Hi {user.first_name},</p>"
                f"<p>Your password reset code is: <strong style='font-size:24px;letter-spacing:4px'>{code}</strong></p>"
                f"<p>This code expires in <strong>15 minutes</strong>. "
                f"If you didn't request a reset, you can safely ignore this email.</p>"
                f"<p>— The Audity Team</p>"
            )
            msg = EmailMultiAlternatives(
                subject="Your Audity password reset code",
                body=plain,
                from_email=from_email,
                to=[user.email],
            )
            msg.attach_alternative(html, "text/html")
            msg.send(fail_silently=False)
        except Exception as e:
            logger.error("Failed to send password reset email to %s: %s", email, e)
            return Response(
                {"error": {"code": "email_failed", "message": "Could not send reset email. Please try again."}},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        logger.info("Password reset OTP sent to: %s", email)
        return Response({"message": "If that email is registered, a reset code has been sent."})


class PasswordResetConfirmView(APIView):
    """
    POST /api/v1/auth/password-reset/confirm/
    Body: { "email": "...", "code": "123456", "new_password": "...", "confirm_password": "..." }
    """

    authentication_classes = []   # expired tokens must not block this public endpoint
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetConfirmRateThrottle]

    def post(self, request):
        email = request.data.get("email", "").lower().strip()
        code = str(request.data.get("code", "")).strip()
        new_password = request.data.get("new_password", "")
        confirm_password = request.data.get("confirm_password", "")

        if not all([email, code, new_password, confirm_password]):
            return Response(
                {"error": {"code": "missing_fields", "message": "All fields are required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if new_password != confirm_password:
            return Response(
                {"error": {"code": "password_mismatch", "message": "Passwords do not match."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if len(new_password) < 10:
            return Response(
                {"error": {"code": "password_too_short", "message": "Password must be at least 10 characters."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.get(email=email, is_active=True)
        except User.DoesNotExist:
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid or expired reset code."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        otp = (
            PasswordResetOTP.objects.filter(user=user, used=False)
            .order_by("-created_at")
            .first()
        )

        if not otp:
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid or expired reset code."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Per-code attempt cap — independent of PasswordResetConfirmRateThrottle,
        # which only limits requests per IP. A 6-digit code is only safe against
        # a guesser spread across many IPs if wrong guesses are also counted
        # against the code itself. On the 5th wrong guess the code is killed
        # outright (otp.used = True) so there is nothing left to keep guessing,
        # even from a fresh IP.
        attempts_key = _password_reset_attempts_key(otp.id)
        attempts = cache.get(attempts_key, 0)
        if attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
            otp.used = True
            otp.save(update_fields=["used"])
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid or expired reset code."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not otp.verify(code):
            attempts += 1
            cache.set(attempts_key, attempts, timeout=900)  # matches the OTP's own 15-minute validity
            if attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
                otp.used = True
                otp.save(update_fields=["used"])
            return Response(
                {"error": {"code": "invalid_code", "message": "Invalid or expired reset code."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cache.delete(attempts_key)
        otp.used = True
        otp.save(update_fields=["used"])

        user.set_password(new_password)
        user.token_version = (user.token_version or 0) + 1
        user.failed_login_attempts = 0
        user.locked_until = None
        user.save(update_fields=["password", "token_version", "failed_login_attempts", "locked_until"])
        _revoke_phone_sessions(user, "password_changed")

        # Same invalidation as ChangePasswordView: token_version bump is the
        # primary signal; explicit revoke keeps the status endpoint definitive.
        try:
            OfflineVerifier.revoke_for_user(user)
        except Exception as _ov_err:
            logger.warning("Offline verifier revoke failed for %s: %s", email, _ov_err)

        logger.info("Password reset successful for: %s", email)
        return Response({"message": "Password reset successfully. You can now log in."})


def _staff_membership_payload(user):
    """Role and module permissions for a staff (sub-account) sign-in response."""
    from apps.tenancy.models import Membership, ModulePermission as _MP
    membership = (
        Membership.objects.filter(user=user, is_active=True)
        .order_by("-created_at")
        .first()
    )
    if membership is None:
        return None
    return {
        "role": membership.role,
        "module_permissions": list(
            _MP.objects.filter(membership=membership).values("module", "access_level")
        ),
    }


class SubAccountLoginView(APIView):
    """
    POST /api/v1/auth/staff-login/
    Body: { "username": "john", "org_slug": "acme-corp", "password": "..." }

    Dedicated login endpoint for sub-accounts (team members).

    Security:
      - Resolves email as username@org_slug — never exposes direct email lookup.
      - Generic error message prevents username/org enumeration.
      - Applies same lockout logic as main LoginView.
      - Verifies: user is_sub_account, membership is_active, org subscription not canceled.
      - Sub-accounts are pre-verified (no email check needed).
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        from apps.tenancy.models import Membership

        username = (request.data.get("username") or "").strip().lower()
        org_slug = (request.data.get("org_slug") or "").strip().lower()
        password = request.data.get("password", "")
        ip = get_client_ip(request)

        if not username or not org_slug or not password:
            return Response(
                {"error": {"code": "invalid_credentials", "message": "Username, workspace, and password are required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate slug format to prevent injection.
        # Run a constant-time dummy hash even on format failure to prevent
        # timing-oracle attacks (invalid format fails fast; valid format hits
        # the DB — measurable difference reveals valid username/org pairs).
        import re
        if not re.match(r'^[a-z0-9\-]{1,100}$', org_slug) or not re.match(r'^[a-z0-9_\-\.]{1,100}$', username):
            from django.contrib.auth.hashers import check_password
            check_password(password, 'pbkdf2_sha256$870000$dummy$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=')
            return Response(
                {"error": {"code": "invalid_credentials", "message": "Invalid username, workspace, or password."}},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = f"{username}@{org_slug}"
        # Generic denial — never reveals which field is wrong
        _deny = Response(
            {"error": {"code": "invalid_credentials", "message": "Invalid username, workspace, or password."}},
            status=status.HTTP_401_UNAUTHORIZED,
        )

        try:
            user = User.objects.get(email=email, is_active=True)
        except User.DoesNotExist:
            logger.warning("Staff login: unknown email %s from %s", email, ip)
            return _deny

        # Only sub-accounts may use this endpoint — owner tries → use main login
        if not user.is_sub_account:
            logger.warning("Non-sub-account tried staff login endpoint: %s from %s", email, ip)
            return _deny

        # Lockout check
        if user.is_locked:
            seconds_left = int((user.locked_until - timezone.now()).total_seconds())
            minutes_left = max(1, (seconds_left + 59) // 60)
            return Response(
                {"error": {"code": "account_locked", "message": f"Too many failed attempts. Account locked for {minutes_left} more minute(s)."}},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Authenticate password
        auth_user = django_authenticate(request, username=email, password=password)
        if auth_user is None: 
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= MAX_LOGIN_ATTEMPTS:
                user.locked_until = timezone.now() + timedelta(minutes=LOCKOUT_MINUTES)
                logger.warning("Staff account locked after %d failures: %s from %s", user.failed_login_attempts, email, ip)
            user.save(update_fields=["failed_login_attempts", "locked_until"])
            return _deny

        # Clear failure counter
        user.failed_login_attempts = 0
        user.locked_until = None
        user.last_login_ip = ip
        user.save(update_fields=["failed_login_attempts", "locked_until", "last_login_ip"])

        # Find active membership
        memberships = Membership.objects.filter(
            user=user, is_active=True
        ).select_related("organisation__subscription").order_by("-created_at")

        if not memberships.exists():
            logger.warning("Staff login: no active membership for %s", email)
            return Response(
                {"error": {"code": "no_access", "message": "Your account has been deactivated. Contact your administrator."}},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Check parent org subscription — block if expired, canceled, or unpaid.
        # Uses the Subscription.is_active property which also checks period_end/trial_end
        # so sub-accounts are blocked the moment the owner's subscription lapses.
        org = memberships.first().organisation
        try:
            sub = org.subscription
            if sub is not None and not sub.is_active:  # type: ignore[union-attr]
                logger.warning("Staff login blocked — org subscription %s for %s", sub.status, email)  # type: ignore[union-attr]
                return Response(
                    {"error": {"code": "subscription_inactive", "message": "Your workspace subscription has expired or been canceled. Contact your administrator to renew access."}},
                    status=status.HTTP_403_FORBIDDEN,
                )
        except Exception:
            pass  # No subscription record = unrestricted (free/legacy)

        # 2-step sign-in: a staff member who turned it on must also give the
        # code. Same short-lived challenge the owner login uses; tokens are
        # only issued by /auth/mfa/verify/ once the code is right.
        if user.mfa_enabled:
            mfa_token = TimestampSigner(salt=MFA_CHALLENGE_SALT).sign(str(user.pk))
            logger.info("MFA challenge issued for staff account: %s", email)
            return Response({"mfa_required": True, "mfa_token": mfa_token})

        tokens = _issue_tokens(user)
        logger.info("Staff account authenticated: %s from %s", email, ip)

        try:
            from apps.core.models import AuditLog as _AL
            _AL.log(
                action=_AL.LOGIN,
                user=user,
                organisation=org,
                model_name='User',
                object_id=str(user.id),
                object_repr=user.email,
                request=request,
            )
        except Exception:
            pass

        # Include membership + module permissions so the frontend can set role
        # atomically at login — eliminates the memberRole=null loading window
        # that caused "Failed to load X" errors and optimistic sidebar display.
        return Response({
            "access": tokens["access"],
            "refresh": tokens["refresh"],
            "user": UserProfileSerializer(user).data,
            "organisations": _get_user_organisations(user),
            "membership": _staff_membership_payload(user),
        })
