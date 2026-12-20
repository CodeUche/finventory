"""
Who may use the phone app, in one place.

ONE function set is used by the per-request gate, by sign-in and by refresh, so the rules
cannot drift apart (security review finding 3).
"""

from django.conf import settings

from apps.core.middleware import SENTINEL, _set_org, _set_user

# Roles that never reach the phone app, whatever Membership.mobile_level says.
BLOCKED_ROLES = frozenset({"employee", "partner_contact"})


class Refusal(Exception):
    """A rule says no. Carries the HTTP status and a stable code the app can show."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message or code


NOT_AVAILABLE = ("mobile_not_available_for_account",
                 "The phone app is not available for this account.")


def check_account(user) -> None:
    """Rules about the PERSON. Raises Refusal. Checked on every request, sign-in and refresh."""
    if not getattr(settings, "MOBILE_API_ENABLED", False):
        raise Refusal(503, "mobile_disabled", "The phone app is switched off.")
    if not user.is_active:
        raise Refusal(401, "mobile_session_ended", "This account is not active.")
    if not user.is_verified:
        raise Refusal(403, "email_not_verified", "Please verify your email address first.")
    if user.is_superuser or user.is_staff:
        # Platform support access never comes from a phone.
        raise Refusal(403, *NOT_AVAILABLE)
    if user.is_sub_account:
        raise Refusal(403, "mobile_staff_signin_not_available",
                      "Team-member accounts cannot sign in on the phone app yet.")
    if _has_partner_profile(user):
        raise Refusal(403, *NOT_AVAILABLE)


def _has_partner_profile(user) -> bool:
    from apps.tenancy.models import PartnerProfile
    return PartnerProfile.objects.filter(user=user).exists()


def org_on_partner_plan(org) -> bool:
    sub = getattr(org, "subscription", None)
    plan = getattr(sub, "plan", None)
    return bool(plan and str(plan.slug).startswith("partner-"))


def membership_refusal(membership):
    """Rules about one membership. Returns a Refusal (not raised) or None."""
    if membership.role in BLOCKED_ROLES:
        return Refusal(403, *NOT_AVAILABLE)
    org = membership.organisation
    if not org.is_active:
        return Refusal(403, "not_a_member", "This business is not active.")
    if org_on_partner_plan(org):
        return Refusal(403, *NOT_AVAILABLE)
    return None


def usable_memberships(user):
    """Active memberships in which the phone could work at all (level above off, role and plan allow).

    Reads the person's own membership rows (RLS membership_select policy, via app.current_user_id),
    then loads each business under its own business setting, as the existing code does.
    """
    from apps.tenancy.models import Membership, Organisation

    _set_user(str(user.pk))
    _set_org(SENTINEL)
    rows = list(
        Membership.objects.filter(user=user, is_active=True)
        .exclude(mobile_level=Membership.MobileLevel.OFF)
        .values_list("pk", "organisation_id")
    )
    usable = []
    for pk, org_id in rows:
        _set_org(str(org_id))
        try:
            membership = Membership.objects.get(pk=pk)
            membership.organisation = Organisation.objects.select_related("subscription__plan").get(pk=org_id)
        except Exception:
            continue
        if membership_refusal(membership) is None:
            usable.append(membership)
    _set_org(SENTINEL)
    return usable


def all_memberships_for_display(user):
    """Every active membership with the reason the phone is blocked, if it is. Used by me/ and sign-in."""
    from apps.tenancy.models import Membership, Organisation

    _set_user(str(user.pk))
    _set_org(SENTINEL)
    rows = list(Membership.objects.filter(user=user, is_active=True).values_list("pk", "organisation_id"))
    out = []
    for pk, org_id in rows:
        _set_org(str(org_id))
        try:
            membership = Membership.objects.get(pk=pk)
            membership.organisation = Organisation.objects.select_related("subscription__plan").get(pk=org_id)
        except Exception:
            continue
        refusal = membership_refusal(membership)
        blocked = refusal.code if refusal else None
        if not blocked and membership.mobile_level == Membership.MobileLevel.OFF:
            blocked = "mobile_access_off"
        out.append((membership, blocked))
    _set_org(SENTINEL)
    return out
