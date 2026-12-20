"""
Phone account extras: delete my account, and the read-only plan status.

SECURITY SENSITIVE (reviewed by the security auditor before any merge): deleting an account.

What deleting does
  * the person proves it is them (password, plus an authenticator code when 2-step is on)
  * they are signed out everywhere at once (every phone, and the desktop) and cannot sign in
  * 30 days later the PERSON is anonymised (name, email, phone, sign-in secrets)
  * businesses and their sales, tax and accounting records are NEVER deleted or edited here
"""

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from .account_models import AccountDeletionCode, AccountDeletionRequest
from .eligibility import Refusal
from . import services

logger = logging.getLogger(__name__)

GRACE_DAYS = 30
DELETE_TRIES_PER_HOUR = 5          # every try counts, right or wrong
CODE_MINUTES = 15
CODE_MAX_GUESSES = 5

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
    """Names of businesses where `user` is the only active owner. Each business is looked at inside
    organisation_context, which puts the neutral setting back even if something fails."""
    from apps.core.middleware import SENTINEL, _set_org, _set_user
    from apps.core.tenant_context import organisation_context
    from apps.tenancy.models import Membership, Organisation

    _set_user(str(user.pk))
    _set_org(SENTINEL)
    mine = list(Membership.objects.filter(user=user, role="owner", is_active=True).values_list("organisation_id", flat=True))
    names = []
    for org_id in mine:
        with organisation_context(org_id):
            others = Membership.objects.filter(organisation_id=org_id, role="owner", is_active=True).exclude(user=user)
            if not others.exists():
                org = Organisation.objects.filter(pk=org_id).first()
                names.append(org.name if org else "")
    return names


def _code_hash(user, code: str) -> str:
    key = f"{settings.SECRET_KEY}:mobile-delete:{user.pk}".encode()
    return hmac.new(key, str(code).encode(), hashlib.sha256).hexdigest()


def _spend_try(user):
    """One try of the delete screen (right or wrong), 5 an hour per person. Atomic."""
    key = f"mobile:delete_attempts:{user.pk}"
    cache.add(key, 0, timeout=3600)
    try:
        tries = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=3600)
        tries = 1
    if tries > DELETE_TRIES_PER_HOUR:
        raise Refusal(429, "too_many_attempts", "Too many tries. Please wait an hour.")


def send_delete_code(user) -> None:
    """Make a fresh code (older ones die) and email it from a background task."""
    code = str(secrets.randbelow(900000) + 100000)
    AccountDeletionCode.objects.filter(user=user, used=False).update(used=True)
    AccountDeletionCode.objects.create(user=user, code_hash=_code_hash(user, code))
    subject = "Your Audity account deletion code"
    text = (f"Hi {user.first_name},\n\nYour code to delete your Audity account is: {code}\n\n"
            f"It works once and expires in {CODE_MINUTES} minutes. If this was not you, "
            "change your password now.\n\nThe Audity Team")
    from .tasks import enqueue_email
    enqueue_email(user.email, subject, text)


def _check_delete_code(user, code) -> bool:
    """True once, for the newest unused code, if it is right. Wrong guesses are counted in the
    database (atomic) and the 5th kills the code."""
    code = str(code or "").strip()
    row = AccountDeletionCode.objects.filter(user=user, used=False).order_by("-created_at").first()
    if row is None or not code:
        return False
    if timezone.now() > row.created_at + timedelta(minutes=CODE_MINUTES):
        return False
    AccountDeletionCode.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1)
    row.refresh_from_db(fields=["attempts"])
    if row.attempts > CODE_MAX_GUESSES:
        AccountDeletionCode.objects.filter(pk=row.pk).update(used=True)
        return False
    if not hmac.compare_digest(_code_hash(user, code), row.code_hash):
        if row.attempts >= CODE_MAX_GUESSES:
            AccountDeletionCode.objects.filter(pk=row.pk).update(used=True)
        return False
    # claim it: only one request can win
    return AccountDeletionCode.objects.filter(pk=row.pk, used=False).update(used=True) == 1


def request_deletion(request, user, password: str, mfa_code: str, acknowledge_business_kept: bool,
                     email_code: str = ""):
    """Raises Refusal. Returns the AccountDeletionRequest, or None when an emailed code was just sent
    (the person has no 2-step, so the call must be repeated with that code)."""
    from apps.authentication.views import LOCKOUT_MINUTES
    from apps.authentication.models import OfflineVerifier

    _spend_try(user)
    if user.is_locked:
        raise Refusal(429, "account_locked", f"Too many failed attempts. Try again in {LOCKOUT_MINUTES} minutes.")
    if not password or not isinstance(password, str) or not user.check_password(password):
        services.record_failed_password(user)
        raise Refusal(400, "wrong_password", "Your password is required to delete your account.")
    # The sole-owner question comes BEFORE any code is spent, so a 409 never burns a good code.
    sole = sole_owner_businesses(user)
    if sole and not acknowledge_business_kept:
        raise Refusal(409, "sole_owner_confirmation_needed",
                      "You are the only owner of: " + ", ".join(sole) +
                      ". Deleting your account does not delete the business or its records. "
                      "Confirm to go on.")

    if user.mfa_enabled:
        if not services.check_second_factor(user, mfa_code):
            services.record_failed_password(user)       # a wrong code counts toward the same lock
            raise Refusal(400, "invalid_code", "A valid authenticator code is required.")
    elif str(email_code or "").strip():
        if not _check_delete_code(user, email_code):
            services.record_failed_password(user)
            raise Refusal(400, "invalid_code", "That code is wrong or has expired. Ask for a new one.")

    if not user.mfa_enabled and not str(email_code or "").strip():
        send_delete_code(user)
        return None

    now = timezone.now()
    try:
        with transaction.atomic():
            if AccountDeletionRequest.objects.filter(user=user, state=AccountDeletionRequest.State.PENDING).exists():
                raise Refusal(409, "already_requested", "Your account is already waiting to be deleted.")
            try:
                with transaction.atomic():
                    row = AccountDeletionRequest.objects.create(
                        user=user, requested_at=now, scheduled_for=now + timedelta(days=GRACE_DAYS),
                        sole_owner_of=sole,
                    )
            except IntegrityError:           # a second request raced in
                raise Refusal(409, "already_requested", "Your account is already waiting to be deleted.")
            user.is_active = False
            user.token_version = (user.token_version or 0) + 1
            user.failed_login_attempts = 0
            user.save(update_fields=["is_active", "token_version", "failed_login_attempts"])
            services.revoke_all_for_user(user, "account_deleted")
            try:
                OfflineVerifier.revoke_for_user(user)
            except Exception:
                logger.warning("offline verifier revoke failed for user=%s", user.pk, exc_info=True)
    except IntegrityError:
        raise Refusal(409, "already_requested", "Your account is already waiting to be deleted.")
    services.audit(request, user, "account deletion requested",
                   {"scheduled_for": row.scheduled_for.isoformat(), "sole_owner_of": sole})
    _email_confirmation(user, row)
    return row


def _email_confirmation(user, row):
    from .tasks import enqueue_email
    enqueue_email(
        user.email, "Your Audity account will be deleted",
        f"Hi {user.first_name},\n\nYou asked us to delete your Audity account. "
        f"It is closed now and will be removed on {row.scheduled_for:%d %B %Y}.\n\n"
        f"{ACCOUNT_DELETION_RETENTION_TEXT}\n\nIf this was not you, contact support straight away.\n\n"
        "The Audity Team")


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
    org_ids = list(Membership.objects.filter(user=user, is_active=True).values_list("organisation_id", flat=True))
    from apps.core.tenant_context import organisation_context
    for org_id in org_ids:               # one business at a time, so row-level security lets the update through
        with organisation_context(org_id):       # puts the neutral setting back even on an error
            Membership.objects.filter(user=user, organisation_id=org_id, is_active=True).update(is_active=False)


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
        except Exception as exc:
            logger.error("account deletion FAILED for request=%s", pk, exc_info=True)
            try:
                import sentry_sdk
                sentry_sdk.capture_exception(exc)
            except Exception:
                pass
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
