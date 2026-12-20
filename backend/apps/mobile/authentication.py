"""
MobileAuthentication: the one gate for every request that carries "Authorization: Mobile <pass>".

It is a DRF authentication class, not middleware, on purpose: DRF always authenticates first, a
view cannot replace it by overriding permission_classes, and a view that declares its own
authentication_classes without this class simply never accepts a phone pass. Everything below
fails CLOSED.

Order of checks (server_design.md section 6). The first failure ends the request.
"""

import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.apps import apps as django_apps
from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import APIException

from apps.core.middleware import SENTINEL, _set_org, _set_user

from . import tokens
from .allowlist import ALLOWED_QUERY_KEYS, ALLOWLIST
from .eligibility import Refusal, check_account, membership_refusal
from .models import MobileSession

logger = logging.getLogger(__name__)

_LEVEL_RANK = {"off": 0, "view": 1, "full": 2}
_MAX_KEY_LEN = 128


class MobileRefused(APIException):
    """A refusal by the phone gate. status_code and error_code are set per instance."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(detail=message or code)
        self.status_code = status
        self.error_code = code


def _refuse(refusal: Refusal):
    return MobileRefused(refusal.status, refusal.code, refusal.message)


def _bad(code: str, message: str, status: int = 400):
    return MobileRefused(status, code, message)


def canonical_org_id(request) -> str:
    """The one business id the gate allows: a lower-case hyphenated UUID in exactly one header."""
    raw = request.META.get("HTTP_X_ORGANISATION_ID")
    if not raw:
        raise _bad("organisation_required", "The X-Organisation-ID header is required.")
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError):
        raise _bad("organisation_required", "The X-Organisation-ID header is not valid.")
    if str(parsed) != raw:
        raise _bad("organisation_required", "The X-Organisation-ID header is not valid.")
    query = request._request.GET.get("org")
    if query is not None and query != raw:
        raise _bad("organisation_required", "The organisation in the address does not match the header.")
    return raw


class MobileAuthentication(BaseAuthentication):
    keyword = b"mobile"

    def authenticate_header(self, request):
        return 'Mobile realm="audity"'

    def authenticate(self, request):
        auth = get_authorization_header(request).split()
        if not auth or auth[0].lower() != self.keyword:
            return None                      # not a phone pass: another class (or nobody) decides
        try:
            return self._gate(request, auth)
        except (MobileRefused, APIException):
            raise
        except Refusal as exc:
            raise _refuse(exc)
        except Exception:
            # Anything unexpected inside the gate is a refusal, never an open door.
            logger.exception("mobile gate failed closed")
            raise _bad("mobile_unavailable", "The phone app could not be checked right now.", 503)

    # ── the gate ──────────────────────────────────────────────────────────────

    def _gate(self, request, auth):
        # 1. kill switch
        if not getattr(settings, "MOBILE_API_ENABLED", False):
            raise _bad("mobile_disabled", "The phone app is switched off.", 503)

        # 2. pass signature and 10-minute age
        if len(auth) != 2:
            raise _bad("mobile_pass_invalid", "Invalid phone pass.", 401)
        try:
            payload = tokens.read_access_pass(auth[1].decode("ascii", "ignore"))
        except tokens.InvalidPass:
            raise _bad("mobile_pass_invalid", "Invalid or expired phone pass.", 401)

        # 3. session active and within 30 days; 4. the person
        session = (
            MobileSession.objects.select_related("user")
            .filter(pk=_uuid_or_none(payload["s"]), user_id=_uuid_or_none(payload["u"])).first()
        )
        if session is None or not session.is_usable:
            raise _bad("mobile_session_ended", "This phone has been signed out.", 401)
        user = session.user
        if int(payload["v"]) != int(user.token_version or 0) or session.user_token_version != int(user.token_version or 0):
            raise _bad("mobile_session_ended", "Please sign in again.", 401)
        check_account(user)

        # 5. the address must be on the list (exact view class + action or method)
        entry = self._entry_for(request)
        if entry is None:
            logger.warning("mobile gate refused address: session=%s", session.id)
            raise _bad("mobile_endpoint_not_allowed", "This is not available in the phone app.", 403)

        request.mobile_entry = entry
        request._request.mobile_entry = entry

        # 6. phone account endpoints need no business
        if entry.needs_org:
            self._business_checks(request, user, entry)
            self._write_checks(request, entry, user)
        self._mark_used(request, session)
        return (user, session)

    def _entry_for(self, request):
        view = request.parser_context.get("view") if request.parser_context else None
        if view is None:
            return None
        key_name = getattr(view, "action", None) or request.method.lower()
        path = f"{type(view).__module__}.{type(view).__qualname__}"
        entry = ALLOWLIST.get((path, key_name))
        if entry is None:
            return None
        if entry.flag and not getattr(settings, entry.flag, False):
            return None
        method = "GET" if request.method == "HEAD" else request.method
        if method not in entry.methods:
            return None
        # Every renderer must be the trimming renderer, or the reply could skip the whitelist.
        from .renderers import MobileAwareJSONRenderer
        renderers = getattr(view, "renderer_classes", None) or ()
        if not renderers or not all(issubclass(r, MobileAwareJSONRenderer) for r in renderers):
            return None
        return entry

    def _business_checks(self, request, user, entry):
        from apps.tenancy.models import Membership, Organisation

        # 7. one canonical business id
        org_id = canonical_org_id(request)
        request._request._raw_org_id = org_id

        # 8. database session variables, then the live membership
        _set_user(str(user.pk))
        _set_org(org_id)
        membership = Membership.objects.filter(user=user, organisation_id=org_id, is_active=True).first()
        if membership is None:
            raise _bad("not_a_member", "You are not a member of this business.", 403)
        try:
            membership.organisation = Organisation.objects.select_related("subscription__plan").get(
                pk=org_id, is_active=True,
            )
        except Organisation.DoesNotExist:
            raise _bad("not_a_member", "This business is not available.", 403)

        request._request._mobile_org = membership.organisation
        # 9. role and plan
        refusal = membership_refusal(membership)
        if refusal is not None:
            raise _refuse(refusal)

        # 10. the level, read live
        level = membership.mobile_level
        if level == "off" or level not in _LEVEL_RANK:
            raise _bad("mobile_access_off", "Phone access is turned off for you in this business.", 403)
        if _LEVEL_RANK[level] < _LEVEL_RANK[entry.level]:
            raise _bad("mobile_level_too_low", "Your phone access level does not allow this.", 403)

        # 11. no exports from phones: only query keys on the allowed list get through, so
        # ?dl=csv, ?dl=xlsx, ?format=, ?export= and any key added to a view later are refused.
        for key in request._request.GET.keys():
            if key not in ALLOWED_QUERY_KEYS:
                raise _bad("mobile_endpoint_not_allowed", "That option is not available in the phone app.", 403)

    def _write_checks(self, request, entry, user=None):
        if entry.input_fields is None and not entry.needs_key:
            return
        # 12. Idempotency-Key, then the input whitelist, foreign keys and any extra rule
        if entry.needs_key:
            key = request.headers.get("Idempotency-Key", "").strip()
            if not key or len(key) > _MAX_KEY_LEN:
                raise _bad("idempotency_key_required",
                           "Send an Idempotency-Key header (1 to 128 characters) with every save.")
        if entry.input_fields is not None:
            data = request.data
            if not hasattr(data, "keys"):
                raise _bad("field_not_allowed_on_phone", "The request body must be an object.")
            extra = sorted(set(data.keys()) - entry.input_fields)
            if extra:
                raise _bad("field_not_allowed_on_phone",
                           "These fields cannot be sent from the phone app: " + ", ".join(extra))
            org_id = request._request._raw_org_id
            for name, model_path in entry.fk_inputs.items():
                value = data.get(name)
                if value in (None, ""):
                    continue
                model = django_apps.get_model(model_path)
                try:
                    exists = model.objects.filter(pk=value, organisation_id=org_id).exists()
                except Exception:
                    exists = False
                if not exists:
                    raise _bad("invalid_reference", f"{name}: not found in this business.")
        if entry.rule == "expense_create":
            self._expense_rule(request.data)
        elif entry.rule == "sale_create":
            from . import money
            money.sale_pre(request, request._request._mobile_org, user)
        elif entry.rule == "payment_create":
            from . import money
            kwargs = (request.parser_context or {}).get("kwargs", {})
            money.payment_pre(request, request._request._mobile_org, kwargs.get("pk"), user)

    @staticmethod
    def _expense_rule(data):
        truthy = str(data.get("is_income", "")).strip().lower() in ("1", "true", "yes", "on")
        if truthy:
            raise _bad("field_not_allowed_on_phone", "A phone cannot record income.")
        try:
            amount = Decimal(str(data.get("amount", "")))
        except (InvalidOperation, ValueError):
            raise _bad("invalid_amount", "A valid amount is required.")
        ceiling = Decimal(str(getattr(settings, "MOBILE_EXPENSE_MAX_AMOUNT", "0")))
        if amount < Decimal("0.01") or amount > ceiling:
            raise _bad("invalid_amount", f"The amount must be between 0.01 and {ceiling}.")

    @staticmethod
    def _mark_used(request, session):
        # The marker the audit trail reads. Set on the DRF request AND the Django request under it,
        # because AuditTrailMiddleware only ever sees the Django one. Built from the session row,
        # never from anything the client sent.
        request.mobile_session = session
        request._request.mobile_session = session
        now = timezone.now()
        if session.last_used_at is None or (now - session.last_used_at).total_seconds() > 60:
            MobileSession.objects.filter(pk=session.pk).update(last_used_at=now)


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError):
        return uuid.UUID(int=0)
