"""
Phone account extras: delete my account, and the read-only plan status.

SECURITY SENSITIVE (reviewed by the security auditor before any merge): deleting an account.

What deleting does
  * the person proves it is them (password, plus an authenticator code when 2-step is on)
  * they are signed out everywhere at once (every phone, and the desktop) and cannot sign in
  * 30 days later the PERSON is anonymised (name, email, phone, sign-in secrets)
  * businesses and their sales, tax and accounting records are NEVER deleted or edited here
"""

import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .account_models import AccountDeletionRequest
from .eligibility import Refusal
from . import services

logger = logging.getLogger(__name__)

GRACE_DAYS = 30

# The wording the app shows before the person confirms. One place, easy to change. The tax adviser
# confirms the retention sentence before launch (see the report).
ACCOUNT_DELETION_RETENTION_TEXT = (
    "Your account will be closed now and your name, email address, phone number and sign-in details "
    "will be removed after 30 days. Your business's sales, invoices, tax and accounting records are "
    "not deleted. The law requires them to be kept, so they stay, with \"Deleted user\" shown in "
    "place of your name. If you are the only owner of a business, that business and its records stay "
    "as they are. To change your mind within 30 days, contact support."
)

DELETED_FIRST_NAME = "Deleted"
DELETED_LAST_NAME = "user"


def sole_owner_businesses(user) -> list[str]:
    """Names of businesses where `user` is the only active owner."""
    from apps.core.middleware import SENTINEL, _set_org, _set_user
    from apps.tenancy.models import Membership

    _set_user(str(user.pk))
    _set_org(SENTINEL)
    mine = list(Membership.objects.filter(user=user, role="owner", is_active=True).values_list("organisation_id", flat=True))
    names = []
    for org_id in mine:
        _set_org(str(org_id))
        others = Membership.objects.filter(organisation_id=org_id, role="owner", is_active=True).exclude(user=user)
        if not others.exists():
            from apps.tenancy.models import Organisation
            org = Organisation.objects.filter(pk=org_id).first()
            names.append(org.name if org else "")
    _set_org(SENTINEL)
    return names


def request_deletion(request, user, password: str, mfa_code: str, acknowledge_business_kept: bool):
    """Raises Refusal. Returns the AccountDeletionRequest. Everything that ends sessions happens in
    one transaction with the request row, so there is never a half-done state."""
    from apps.authentication.views import LOCKOUT_MINUTES
    from apps.authentication.models import OfflineVerifier

    if user.is_locked:
        raise Refusal(429, "account_locked", f"Too many failed attempts. Try again in {LOCKOUT_MINUTES} minutes.")
    if not password or not isinstance(password, str) or not user.check_password(password):
        services.record_failed_password(user)
        raise Refusal(400, "wrong_password", "Your password is required to delete your account.")
    if user.mfa_enabled and not services.check_second_factor(user, mfa_code):
        raise Refusal(400, "invalid_code", "A valid authenticator code is required.")

    sole = sole_owner_businesses(user)
    if sole and not acknowledge_business_kept:
        raise Refusal(409, "sole_owner_confirmation_needed",
                      "You are the only owner of: " + ", ".join(sole) +
                      ". Deleting your account does not delete the business or its records. "
                      "Confirm to go on.")

    now = timezone.now()
    with transaction.atomic():
        if AccountDeletionRequest.objects.filter(user=user, state=AccountDeletionRequest.State.PENDING).exists():
            raise Refusal(409, "already_requested", "Your account is already waiting to be deleted.")
        row = AccountDeletionRequest.objects.create(
            user=user, requested_at=now, scheduled_for=now + timedelta(days=GRACE_DAYS), sole_owner_of=sole,
        )
        user.is_active = False
        user.token_version = (user.token_version or 0) + 1
        user.failed_login_attempts = 0
        user.save(update_fields=["is_active", "token_version", "failed_login_attempts"])
        services.revoke_all_for_user(user, "account_deleted")
        try:
            OfflineVerifier.revoke_for_user(user)
        except Exception:
            logger.warning("offline verifier revoke failed for user=%s", user.pk, exc_info=True)
    services.audit(request, user, "account deletion requested",
                   {"scheduled_for": row.scheduled_for.isoformat(), "sole_owner_of": sole})
    _email_confirmation(user, row)
    return row


def _email_confirmation(user, row):
    try:
        from django.conf import settings
        from django.core.mail import send_mail
        send_mail(
            subject="Your Audity account will be deleted",
            message=(
                f"Hi {user.first_name},\n\nYou asked us to delete your Audity account. "
                f"It is closed now and will be removed on {row.scheduled_for:%d %B %Y}.\n\n"
                f"{ACCOUNT_DELETION_RETENTION_TEXT}\n\nIf this was not you, contact support straight away.\n\n"
                "The Audity Team"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com"),
            recipient_list=[user.email], fail_silently=True,
        )
    except Exception:
        logger.warning("could not send deletion email", exc_info=True)


def cancel_deletion(user) -> bool:
    """Support tool (management command): reopen an account still inside its 30 days."""
    with transaction.atomic():
        row = (AccountDeletionRequest.objects.select_for_update()
               .filter(user=user, state=AccountDeletionRequest.State.PENDING).first())
        if row is None:
            return False
        row.state = AccountDeletionRequest.State.CANCELLED
        row.finished_at = timezone.now()
        row.save(update_fields=["state", "finished_at"])
        user.is_active = True
        user.save(update_fields=["is_active"])
    return True


def anonymise_user(user) -> None:
    """Turn the person into 'Deleted user'. Rows that point at this user (created_by and so on) stay,
    so ledgers and audit trails keep working. No business record is edited."""
    from apps.authentication.models import OfflineVerifier, PasswordResetOTP
    from apps.core.middleware import SENTINEL, _set_org, _set_user
    from apps.tenancy.models import Membership
    from .models import MobileSession

    user.email = f"deleted-{user.pk}@deleted.invalid"
    user.first_name = DELETED_FIRST_NAME
    user.last_name = DELETED_LAST_NAME
    user.phone = ""
    user.avatar = None
    user.is_active = False
    user.mfa_enabled = False
    user.mfa_secret = ""
    user.mfa_secret_pending = ""
    user.mfa_backup_codes = []
    user.last_login_ip = None
    user.set_password(secrets.token_urlsafe(48))
    user.token_version = (user.token_version or 0) + 1
    user.save()
    PasswordResetOTP.objects.filter(user=user).delete()
    try:
        OfflineVerifier.revoke_for_user(user)
    except Exception:
        logger.warning("offline verifier revoke failed", exc_info=True)
    MobileSession.objects.filter(user=user).delete()
    _set_user(str(user.pk))
    _set_org(SENTINEL)
    Membership.objects.filter(user=user, is_active=True).update(is_active=False)


def finalize_due_deletions(now=None) -> int:
    """Daily job: anonymise every person whose 30 days are over."""
    from apps.authentication.models import User
    now = now or timezone.now()
    done = 0
    due = list(AccountDeletionRequest.objects.filter(
        state=AccountDeletionRequest.State.PENDING, scheduled_for__lte=now).values_list("pk", flat=True))
    for pk in due:
        try:
            with transaction.atomic():
                row = AccountDeletionRequest.objects.select_for_update().get(pk=pk)
                if row.state != AccountDeletionRequest.State.PENDING:
                    continue
                anonymise_user(User.objects.select_for_update().get(pk=row.user_id))
                row.state = AccountDeletionRequest.State.DONE
                row.finished_at = timezone.now()
                row.save(update_fields=["state", "finished_at"])
                done += 1
        except Exception:
            logger.exception("account deletion failed for request=%s", pk)
    return done


# ── plan status (read only; no prices, no upgrade) ────────────────────────────

PLAN_ENDED_MESSAGE = "Your plan has ended. Manage your plan in the Audity desktop app, or contact support."


def plan_status(org) -> dict:
    sub = getattr(org, "subscription", None)
    if sub is None:
        return {"plan_name": "", "state": "none", "is_active": False, "ends_on": None,
                "message": PLAN_ENDED_MESSAGE}
    plan_name = sub.plan.name if sub.plan_id else ""
    is_active = bool(sub.is_active)
    trial = sub.status == sub.Status.TRIALING
    end = sub.trial_end if trial else sub.current_period_end
    if is_active:
        state = "trial" if trial else "active"
        message = ""
    else:
        state = "canceled" if sub.status == sub.Status.CANCELED else "expired"
        message = PLAN_ENDED_MESSAGE
    return {"plan_name": plan_name, "state": state, "is_active": is_active,
            "ends_on": end.date().isoformat() if end else None, "message": message}
