"""Tenancy views: Organisations, Memberships, Invitations."""

import logging
import re

from django.utils import timezone
from rest_framework import serializers as drf_serializers
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

logger = logging.getLogger(__name__)

from apps.core.middleware import _set_org
from apps.core.permissions import IsOwnerOrAdmin, _effective_module_level, _get_or_resolve_org, has_minimum_role
from apps.core.tenant_context import bound_to, tenant_ids_for, tenant_of
from apps.core.throttles import BankResolveRateThrottle, InvitationRateThrottle

# Nigerian NUBAN account numbers are exactly 10 digits.
# Bank codes are 3–6 digit strings assigned by the CBN.
_ACCOUNT_NUMBER_RE = re.compile(r"^\d{10}$")
_BANK_CODE_RE = re.compile(r"^\d{3,6}$")

from .models import EmailConfig, Invitation, Membership, ModulePermission, Organisation, PartnerAccessRequest
from .serializers import InvitationSerializer, MembershipSerializer, ModulePermissionSerializer, OrganisationSerializer
from .services import OrganisationService

# Default maximum when no subscription plan is attached
_DEFAULT_MAX_TEAM_MEMBERS = 3


def _get_max_team_members(org) -> int:
    """
    Return the maximum number of non-owner team members allowed for this org,
    read from the org's subscription plan features (key: 'max_users').

    Falls back to _DEFAULT_MAX_TEAM_MEMBERS if no subscription / plan exists.
    """
    try:
        sub = getattr(org, "subscription", None)
        if sub and sub.plan:
            val = sub.plan.features.get("max_users")
            if val is not None:
                return int(val)
    except Exception:
        pass
    return _DEFAULT_MAX_TEAM_MEMBERS


def _audit_value(v):
    """Audit changes are stored as JSON: Decimals become strings."""
    from decimal import Decimal
    return str(v) if isinstance(v, Decimal) else v


class EmailConfigSerializer(drf_serializers.ModelSerializer):
    """Serializer for per-org SMTP configuration. Password is write-only."""
    smtp_password = drf_serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = EmailConfig
        fields = [
            "id", "smtp_host", "smtp_port", "smtp_username", "smtp_password",
            "use_tls", "from_name", "from_email", "is_active",
        ]


class OrganisationViewSet(viewsets.ModelViewSet):
    """
    CRUD for organisations.

    - List: returns organisations the authenticated user belongs to.
    - Create: creates a new organisation and makes the user OWNER.
    - Retrieve/Update/Delete: requires ADMIN role.
    """

    serializer_class = OrganisationSerializer
    permission_classes = [IsAuthenticated]

    # C-1 — fields on the org object that are privileged rather than cosmetic.
    #
    # Changing the payout bank account is a direct fraud vector (money moves to
    # a different account, and `validate_bank_account_number` happily accepts any
    # well-formed NUBAN). Flipping `is_active` false has the same blast radius as
    # DELETE: `resolve_organisation()` requires is_active=True, so it locks every
    # member — including the owner — out of all business data.
    #
    # Everything NOT listed here (name, tax ID, address, currency, accounting
    # settings, …) needs owner, admin, or the Settings tick ("Enter & Save" or
    # full). Founder decision 2026-12-08.
    #
    # Widening/narrowing either boundary is deliberately a one-line change here.
    #
    # Bank details sit at admin+, not owner-only, because SettingsPage.tsx:99
    # treats admin as owner-equivalent (`isOwner = role === 'owner' || role ===
    # 'admin'`) and renders an editable bank form for both. Owner-only would give
    # every admin a silent 403 on a form the UI shows as editable. admin+ still
    # closes the reported hole: viewer/employee/staff/accountant/manager are all
    # refused, and admin is an explicitly granted, high-trust role.
    ADMIN_ONLY_FIELDS = frozenset({
        "bank_account_number", "bank_name", "bank_account_name", "bank_sort_code",
        "charges_vat", "input_vat_share_percent",
    })
    # `is_active` stays owner-only: no UI anywhere sends it for an organisation
    # (every frontend `is_active` write targets email config, Paystack config or a
    # Membership), so the tighter gate costs nothing and its blast radius is
    # identical to DELETE.
    OWNER_ONLY_FIELDS = frozenset({"is_active"})
    # Fields worth recording old→new values for, individually.
    AUDITED_FIELDS = ADMIN_ONLY_FIELDS

    def get_object(self):
        """The business named in the URL decides both the rights and the tenant.

        ``IsOwnerOrAdmin`` only looks at the X-Organisation-ID business, so an
        owner of one business could administer another where they are merely a
        viewer. Check the role again on the business actually being changed.
        """
        org = super().get_object()
        if IsOwnerOrAdmin in self.permission_classes:
            self._require_role(org, "admin", "Only an owner or admin of this organisation can do that.")
        _set_org(str(org.id))
        return org

    def _require_role(self, org, minimum_role, message):
        """Raise PermissionDenied unless caller holds `minimum_role` (superusers pass)."""
        from rest_framework.exceptions import PermissionDenied

        if getattr(self.request.user, "is_superuser", False):
            return
        if not has_minimum_role(self.request.user, org, minimum_role):
            raise PermissionDenied(message)

    def update(self, request, *args, **kwargs):
        org = self.get_object()
        keys = request.data.keys()

        # Owners and admins resolve to "edit"; everyone else needs the tick.
        if not (request.user.is_superuser
                or _effective_module_level(request.user, org, "settings") in ("write", "edit")):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to change company settings.")

        if self.OWNER_ONLY_FIELDS.intersection(keys):
            self._require_role(
                org, "owner",
                "Only the organisation owner can activate or deactivate the organisation.",
            )
        touched = self.ADMIN_ONLY_FIELDS.intersection(keys)
        if touched:
            self._require_role(
                org, "admin",
                "Only an owner or admin can change this organisation setting.",
            )

        before = {f: getattr(org, f, None) for f in self.AUDITED_FIELDS.intersection(touched)}
        response = super().update(request, *args, **kwargs)

        if before and 200 <= response.status_code < 300:
            org.refresh_from_db()
            changes = {
                f: {"from": _audit_value(old), "to": _audit_value(getattr(org, f, None))}
                for f, old in before.items()
                if old != getattr(org, f, None)
            }
            if changes:
                # AuditTrailMiddleware only records *that* the org was PATCHed; it
                # never populates `changes`. Log the field-level before/after here
                # so a bank-detail change is individually traceable. Passing
                # `request` sets _audit_logged, which suppresses the generic
                # middleware entry so this doesn't double-log.
                from apps.core.models import AuditLog

                AuditLog.log(
                    action=AuditLog.UPDATE,
                    user=request.user,
                    organisation=org,
                    model_name="tenancy/organisations",
                    object_id=str(org.id),
                    object_repr=org.name,
                    changes=changes,
                    request=request,
                    # Same semantics as AuditTrailMiddleware: true only when the
                    # actor really is the org owner. An admin changing bank
                    # details must not be recorded as an owner action.
                    is_owner_action=(getattr(org, "owner_id", None) == request.user.id),
                )
        return response

    def destroy(self, request, *args, **kwargs):
        # No frontend path deletes an organisation, so owner-only costs nothing
        # and prevents a single request from locking out every member.
        self._require_role(
            self.get_object(), "owner",
            "Only the organisation owner can delete the organisation.",
        )
        return super().destroy(request, *args, **kwargs)

    def get_queryset(self):
        # Set user identity FIRST so the membership_select RLS SENTINEL branch
        # (user_id = app.current_user_id) can fire before any membership query.
        try:
            from apps.core.middleware import _set_user
            _set_user(str(self.request.user.pk))
        except Exception:
            pass

        # Pre-seed app.current_org_id from the raw request header/param BEFORE any
        # membership or org query.  RLS policies on tenancy_membership and
        # tenancy_organisation check this session variable; leaving it at the
        # SENTINEL value blocks all reads even after _set_user() is called.
        raw_org_id = getattr(self.request, '_raw_org_id', None)
        if raw_org_id:
            try:
                from apps.core.middleware import _set_org
                _set_org(str(raw_org_id))
            except Exception:
                pass

        if self.request.user.is_superuser:
            return Organisation.objects.filter(is_active=True)

        # Prefer ORM over raw SQL here — the ORM runs through Django's connection
        # which respects the set_config() calls above, and avoids UUID hex-format
        # mismatches that can cause raw SQL to return empty rows on some backends.
        user_org_ids = list(
            self.request.user.memberships
            .filter(is_active=True)
            .values_list("organisation_id", flat=True)
        )
        user_org_ids = [str(i) for i in user_org_ids]

        # Raw SQL fallback — runs when ORM returned nothing (RLS blocked it).
        # set_config and SELECT are in the same atomic() transaction so the
        # transaction-local user identity (TRUE) is visible to the query even
        # when _set_user() failed earlier and even under pgBouncer transaction mode.
        if not user_org_ids:
            from django.db import connection as _conn, transaction as _tx
            try:
                with _tx.atomic():
                    with _conn.cursor() as cur:
                        # Both GUCs must be set in the same transaction so the
                        # RLS SENTINEL branch fires on fresh pgBouncer connections.
                        cur.execute(
                            "SELECT set_config('app.current_org_id', '00000000-0000-0000-0000-000000000000', TRUE)"
                        )
                        cur.execute(
                            "SELECT set_config('app.current_user_id', %s, TRUE)",
                            [str(self.request.user.pk)],
                        )
                        cur.execute(
                            "SELECT organisation_id FROM tenancy_membership"
                            " WHERE user_id = %s AND is_active = TRUE",
                            [str(self.request.user.pk)],
                        )
                        rows = cur.fetchall()
                        user_org_ids = [str(row[0]) for row in rows]
                        logger.warning(
                            "get_queryset raw-SQL fallback: user=%s found %d org(s): %s",
                            self.request.user.pk, len(rows), user_org_ids,
                        )
            except Exception as exc:
                logger.error(
                    "get_queryset raw-SQL fallback FAILED for user=%s: %s: %s",
                    self.request.user.pk, type(exc).__name__, exc,
                )

        if user_org_ids:
            try:
                from apps.core.middleware import _set_org
                _set_org(str(user_org_ids[0]))
            except Exception:
                pass
        return Organisation.objects.filter(id__in=user_org_ids, is_active=True)

    def create(self, request, *args, **kwargs):
        if getattr(request.user, 'is_sub_account', False):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Sub-accounts cannot create organisations. Contact your administrator.")
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            org = OrganisationService.create_organisation(
                name=serializer.validated_data["name"],
                owner=request.user,
                extra=serializer.validated_data,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("create_organisation failed: %s", exc)
            return Response(
                {"error": {"message": f"Failed to create organisation: {exc}"}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        out = self.get_serializer(org)
        return Response(out.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            throttle_classes=[InvitationRateThrottle])
    def invite(self, request, pk=None):
        """Send an invitation to join this organisation."""
        org = self.get_object()

        # Enforce member limit (owners are excluded from the count; superusers bypass)
        if not request.user.is_superuser:
            max_members = _get_max_team_members(org)
            active_non_owner = Membership.objects.filter(
                organisation=org, is_active=True
            ).exclude(role=Membership.Role.OWNER).count()
            if active_non_owner >= max_members:
                return Response(
                    {"error": {"message": f"Maximum {max_members} team members allowed on your current plan. Upgrade or deactivate a member first."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        email = (request.data.get("email") or "").strip().lower()
        role = request.data.get("role", Membership.Role.STAFF)

        # Validate role against known choices
        valid_roles = {r[0] for r in Membership.Role.choices}
        if role not in valid_roles:
            return Response({"error": {"message": "Invalid role."}}, status=status.HTTP_400_BAD_REQUEST)

        # OWNER is a valid choice, so the check above lets it through. This
        # action is open to admins, which meant an admin could invite an
        # address they control and become a second owner — the role that can
        # rewrite bank details and delete the organisation (H-1). The same rule
        # is already enforced in create_subaccount and
        # MembershipViewSet.partial_update; this was the third path.
        # Ownership transfer has its own flow and is not done by invitation.
        if role == Membership.Role.OWNER:
            return Response(
                {"error": {"message": (
                    "An organisation has one owner. Invite an admin instead, "
                    "or transfer ownership from the team settings."
                )}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Sanitise module_permissions — only allow known module keys and access levels
        _valid_modules = {m[0] for m in ModulePermission.MODULE_CHOICES}
        _valid_levels = {a[0] for a in ModulePermission.ACCESS_CHOICES}
        raw_perms = request.data.get("module_permissions") or {}
        if not isinstance(raw_perms, dict):
            raw_perms = {}
        module_permissions = {
            k: v for k, v in raw_perms.items()
            if k in _valid_modules and v in _valid_levels
        }

        invitation = OrganisationService.invite_member(
            organisation=org,
            email=email,
            role=role,
            invited_by=request.user,
            module_permissions=module_permissions,
        )
        return Response(InvitationSerializer(invitation).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], permission_classes=[IsOwnerOrAdmin], url_path="invitations")
    def list_invitations(self, request, pk=None):
        """GET /organisations/{id}/invitations/ — list all invitations (pending, accepted, rejected)."""
        org = self.get_object()
        invitations = Invitation.objects.filter(organisation=org).select_related(
            "invited_by"
        ).order_by("-created_at")
        return Response(InvitationSerializer(invitations, many=True).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin], url_path="cancel_invitation")
    def cancel_invitation(self, request, pk=None):
        """POST /organisations/{id}/cancel_invitation/ — revoke a pending invitation. Body: { invitation_id }."""
        org = self.get_object()
        invitation_id = request.data.get("invitation_id")
        if not invitation_id:
            return Response({"error": "invitation_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            invitation = Invitation.objects.get(id=invitation_id, organisation=org, is_consumed=False, is_rejected=False)
            invitation.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Invitation.DoesNotExist:
            return Response({"error": "Invitation not found or already consumed."}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=False, methods=["post"], permission_classes=[], throttle_classes=[InvitationRateThrottle])
    def reject_invitation(self, request):
        """POST /organisations/reject_invitation/ — decline an invitation by token. Public — no auth required."""
        token = request.data.get("token")
        if not token:
            return Response({"error": "Token is required."}, status=status.HTTP_400_BAD_REQUEST)
        OrganisationService.reject_invitation(token)
        # Always return 200 regardless of token validity — don't leak whether a token exists
        return Response({"detail": "Invitation declined."})

    @action(detail=False, methods=["get"])
    def my_invitations(self, request):
        """GET /organisations/my_invitations/ — list pending invitations sent to the current user's email."""
        # Invitations sit in OTHER organisations than the caller's, so each is
        # read inside the context of the one that sent it.
        found = []
        for org_id in tenant_ids_for("invitation_email", request.user.email):
            with bound_to(org_id):
                invitations = Invitation.objects.filter(
                    organisation_id=org_id,
                    email__iexact=request.user.email,
                    is_consumed=False,
                    is_rejected=False,
                    expires_at__gte=timezone.now(),
                ).select_related("organisation", "invited_by")
                found += [(i.created_at, InvitationSerializer(i).data) for i in invitations]
        found.sort(key=lambda pair: pair[0], reverse=True)
        return Response([data for _, data in found])

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin], url_path="remove_logo")
    def remove_logo(self, request, pk=None):
        """POST /organisations/{id}/remove_logo/ — clear the organisation logo."""
        org = self.get_object()
        if org.logo:
            org.logo.delete(save=False)
            org.logo = None
            org.save(update_fields=["logo"])
            try:
                from apps.core.models import AuditLog
                AuditLog.log(action=AuditLog.DELETE, user=request.user, organisation=org,
                             model_name='OrganisationLogo', object_id=str(org.id),
                             object_repr=f'Logo for {org.name}', request=request)
            except Exception:
                pass
        return Response(OrganisationSerializer(org).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin], url_path="remove_stamp")
    def remove_stamp(self, request, pk=None):
        """POST /organisations/{id}/remove_stamp/ — clear the company stamp."""
        org = self.get_object()
        if org.company_stamp:
            org.company_stamp.delete(save=False)
            org.company_stamp = None
            org.save(update_fields=["company_stamp"])
            try:
                from apps.core.models import AuditLog
                AuditLog.log(action=AuditLog.DELETE, user=request.user, organisation=org,
                             model_name='OrganisationStamp', object_id=str(org.id),
                             object_repr=f'Stamp for {org.name}', request=request)
            except Exception:
                pass
        return Response(OrganisationSerializer(org).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin], url_path="upload_logo")
    def upload_logo(self, request, pk=None):
        """
        POST /organisations/{id}/upload_logo/
        Body: raw image binary. Content-Type: image/png | image/jpeg | image/webp

        Accepts raw binary instead of multipart to work around Tauri's IPC layer
        serialising FormData as application/x-www-form-urlencoded.
        """
        from django.core.files.base import ContentFile
        from apps.core.validators import sniff_image_bytes
        _MAX_BYTES = 5 * 1024 * 1024
        org = self.get_object()
        body = request.body
        if not body:
            return Response({"error": {"message": "No file data received."}}, status=status.HTTP_400_BAD_REQUEST)
        if len(body) > _MAX_BYTES:
            return Response({"error": {"message": "File too large. Maximum size is 5 MB."}}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        detected_mime = sniff_image_bytes(body[:261])
        if detected_mime is None:
            return Response({"error": {"message": "File is not a valid image."}}, status=status.HTTP_400_BAD_REQUEST)
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(detected_mime, ".jpg")
        if org.logo:
            org.logo.delete(save=False)
        org.logo.save(f"logo_{org.id}{ext}", ContentFile(body), save=True)
        return Response(OrganisationSerializer(org, context={"request": request}).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin], url_path="upload_stamp")
    def upload_stamp(self, request, pk=None):
        """
        POST /organisations/{id}/upload_stamp/
        Body: raw image binary. Content-Type: image/png | image/jpeg | image/webp
        """
        from django.core.files.base import ContentFile
        from apps.core.validators import sniff_image_bytes
        _MAX_BYTES = 5 * 1024 * 1024
        org = self.get_object()
        body = request.body
        if not body:
            return Response({"error": {"message": "No file data received."}}, status=status.HTTP_400_BAD_REQUEST)
        if len(body) > _MAX_BYTES:
            return Response({"error": {"message": "File too large. Maximum size is 5 MB."}}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        detected_mime = sniff_image_bytes(body[:261])
        if detected_mime is None:
            return Response({"error": {"message": "File is not a valid image."}}, status=status.HTTP_400_BAD_REQUEST)
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(detected_mime, ".png")
        if org.company_stamp:
            org.company_stamp.delete(save=False)
        org.company_stamp.save(f"stamp_{org.id}{ext}", ContentFile(body), save=True)
        return Response(OrganisationSerializer(org, context={"request": request}).data)

    @action(detail=True, methods=["get", "put", "patch"], permission_classes=[IsOwnerOrAdmin], url_path="email_config")
    def email_config(self, request, pk=None):
        """GET/PUT /organisations/{id}/email_config/ — manage SMTP settings."""
        org = self.get_object()
        config, _ = EmailConfig.objects.get_or_create(organisation=org)
        if request.method == "GET":
            return Response(EmailConfigSerializer(config).data)
        serializer = EmailConfigSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if "smtp_password" in data and data["smtp_password"]:
            config.smtp_password = data["smtp_password"]
        for field in ["smtp_host", "smtp_port", "smtp_username", "use_tls", "from_name", "from_email", "is_active"]:
            if field in data:
                setattr(config, field, data[field])
        config.save()
        return Response(EmailConfigSerializer(config).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            url_path="create_entity")
    def create_entity(self, request, pk=None):
        """
        POST /tenancy/organisations/{id}/create_entity/
        Creates a child entity under this organisation (Enterprise plan only).
        """
        from apps.subscriptions.models import Subscription
        parent = self.get_object()

        # Check Enterprise plan
        sub = getattr(parent, 'subscription', None)
        plan_slug = sub.plan.slug if sub and sub.plan else ''
        if 'enterprise' not in plan_slug:
            return Response(
                {"error": {"code": "plan_required", "message": "Multi-entity is an Enterprise feature. Upgrade to create child entities."}},
                status=status.HTTP_403_FORBIDDEN,
            )

        name = request.data.get("name", "").strip()
        entity_group_name = request.data.get("entity_group_name", "").strip()
        country = request.data.get("country", parent.country)
        currency = request.data.get("currency", parent.currency)

        if not name:
            return Response(
                {"error": {"code": "validation_error", "message": "Entity name is required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        child = OrganisationService.create_organisation(
            name=name,
            owner=request.user,
            extra={"country": country, "currency": currency, "account_type": parent.account_type},
        )
        child.parent_org = parent
        child.entity_group_name = entity_group_name or name
        child.save(update_fields=["parent_org", "entity_group_name"])

        return Response(self.get_serializer(child).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], permission_classes=[IsOwnerOrAdmin],
            url_path="entities")
    def entities(self, request, pk=None):
        """
        GET /tenancy/organisations/{id}/entities/
        Lists all child entities of this organisation.
        """
        parent = self.get_object()
        children = parent.child_entities.filter(is_active=True, is_deleted=False)
        return Response(self.get_serializer(children, many=True).data)

    @action(detail=True, methods=["post"], url_path="reseed_coa")
    def reseed_coa(self, request, pk=None):
        """
        POST /tenancy/organisations/{id}/reseed_coa/
        Superuser-only. Re-seeds the chart of accounts for an org that is missing it.
        Safe to call multiple times (idempotent via get_or_create).
        """
        from apps.core.permissions import IsSuperuser
        if not IsSuperuser().has_permission(request, self):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only superusers can reseed chart of accounts.")
        org = self.get_object()
        from apps.accounting.services import AccountingService
        from apps.accounting.models import Account
        before = Account.objects.filter(organisation=org).count()
        AccountingService.seed_chart_of_accounts(org)
        from apps.accounting.services import AccountMappingService
        AccountMappingService.complete_from_seeded_chart(org)
        after = Account.objects.filter(organisation=org).count()
        return Response({
            "detail": f"COA reseeded for '{org.name}'.",
            "accounts_before": before,
            "accounts_after": after,
            "accounts_added": after - before,
        })

    @action(detail=False, methods=["post"], throttle_classes=[InvitationRateThrottle])
    def accept_invitation(self, request):
        """Accept a pending invitation using a token."""
        token = request.data.get("token")
        with tenant_of("invitation_token", token):
            return self._accept(request, token)

    def _accept(self, request, token):
        try:
            invitation = Invitation.objects.get(
                token=token,
                is_consumed=False,
                is_rejected=False,
                expires_at__gte=timezone.now(),
            )
        except Invitation.DoesNotExist:
            return Response(
                {"error": {"code": "invalid_token", "message": "Invitation not found or expired."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Only the person the invitation was sent to may use it. Sign-up and sign-in
        # require a verified email, so this proves they own that address. Checked
        # before anything is written: a wrong account does not use the invitation up.
        signed_in = (request.user.email or "").strip().casefold()
        if signed_in != invitation.email.strip().casefold():
            return Response(
                {"error": {"code": "email_mismatch", "message": (
                    f"This invitation was sent to {invitation.email}, but you are signed in as "
                    f"{request.user.email}. Sign out, then sign in or sign up with {invitation.email}."
                )}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        membership = OrganisationService.accept_invitation(invitation, request.user)
        return Response(MembershipSerializer(membership).data)

    @action(detail=False, methods=["get"], permission_classes=[], throttle_classes=[InvitationRateThrottle])
    def preview_invitation(self, request):
        """GET /organisations/preview_invitation/?token=... — public endpoint to fetch invite details from an email link."""
        token = request.query_params.get("token")
        if not token:
            return Response({"error": "Token is required."}, status=status.HTTP_400_BAD_REQUEST)
        with tenant_of("invitation_token", token):
            return self._preview(token)

    def _preview(self, token):
        try:
            invitation = Invitation.objects.select_related("organisation", "invited_by").get(
                token=token,
            )
        except (Invitation.DoesNotExist, Exception):
            # Return the same 404 for invalid UUIDs and genuinely missing tokens
            return Response(
                {"error": "Invitation not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # Return only safe public fields — never expose module_permissions or internal IDs
        return Response({
            "token": str(invitation.token),
            "email": invitation.email,
            "role": invitation.role,
            "org_name": invitation.organisation.name,
            "status": invitation.status,
            "invited_by_name": (
                f"{invitation.invited_by.first_name} {invitation.invited_by.last_name}".strip()
                or invitation.invited_by.email
            ),
            "expires_at": invitation.expires_at,
            "created_at": invitation.created_at,
        })

    @action(detail=True, methods=["get"], url_path="my_membership")
    def my_membership(self, request, pk=None):
        """GET /organisations/{id}/my_membership/ — return the current user's membership + permissions."""
        org = self.get_object()
        try:
            membership = Membership.objects.prefetch_related("module_permissions").get(
                organisation=org, user=request.user, is_active=True
            )
        except Membership.DoesNotExist:
            return Response(
                {"error": {"message": "You are not an active member of this organisation."}},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(MembershipSerializer(membership).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            url_path="create_subaccount", throttle_classes=[InvitationRateThrottle])
    def create_subaccount(self, request, pk=None):
        """
        POST /organisations/{id}/create_subaccount/
        Body: { "username": "john", "password": "secret", "role": "staff" }

        Creates a new user with email = username@<org_slug> and adds them as a member.
        When the org is deleted, the membership cascade-deletes (user remains but loses access).
        """
        org = self.get_object()

        # Enforce member limit (superusers bypass)
        if not request.user.is_superuser:
            max_members = _get_max_team_members(org)
            active_non_owner = Membership.objects.filter(
                organisation=org, is_active=True
            ).exclude(role=Membership.Role.OWNER).count()
            if active_non_owner >= max_members:
                return Response(
                    {"error": {"message": f"Maximum {max_members} team members allowed on your current plan."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        username = (request.data.get("username") or "").strip().lower()
        password = request.data.get("password", "").strip()
        role = request.data.get("role", Membership.Role.STAFF)
        first_name = (request.data.get("first_name") or "").strip() or username.capitalize()
        last_name = (request.data.get("last_name") or "").strip()
        notify_email = (request.data.get("notify_email") or "").strip().lower()

        if not username or not password:
            return Response(
                {"error": {"message": "Username and password are required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if role == Membership.Role.OWNER:
            return Response(
                {"error": {"message": "Cannot create a second owner."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from django.contrib.auth import get_user_model
        User = get_user_model()

        email = f"{username}@{org.slug}"
        if User.objects.filter(email=email).exists():
            return Response(
                {"error": {"message": f"Username '{username}' already exists in this organisation."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.create_user(
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
            is_verified=True,
            is_sub_account=True,
            must_change_password=True,
        )
        membership = Membership.objects.create(
            organisation=org,
            user=user,
            role=role,
            invited_by=request.user,
            is_active=True,
        )

        # Send credentials email to the member's personal email if provided
        if notify_email:
            try:
                from django.core.mail import send_mail
                from django.conf import settings as django_settings
                frontend_url = getattr(django_settings, "FRONTEND_URL", "http://localhost:3000")
                from_email = getattr(django_settings, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com")
                display_name = f"{first_name} {last_name}".strip()
                send_mail(
                    subject=f"You've been added to {org.name} on Audity",
                    message=(
                        f"Hi {display_name},\n\n"
                        f"{request.user.get_full_name() or request.user.email} has created an Audity account for you "
                        f"on the {org.name} workspace.\n\n"
                        f"Your login credentials:\n"
                        f"  Email:    {email}\n"
                        f"  Password: {password}\n"
                        f"  Role:     {role.capitalize()}\n\n"
                        f"Sign in at: {frontend_url}/login\n\n"
                        f"For security, please change your password after your first login.\n\n"
                        f"— The Audity Team"
                    ),
                    from_email=from_email,
                    recipient_list=[notify_email],
                    fail_silently=True,
                )
                logger.info("Credentials email sent to %s for sub-account %s", notify_email, email)
            except Exception as exc:
                logger.error("Failed to send credentials email to %s: %s", notify_email, exc)

        return Response(MembershipSerializer(membership).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"], url_path="resolve_bank_account",
            throttle_classes=[BankResolveRateThrottle])
    def resolve_bank_account(self, request):
        """
        GET /organisations/resolve_bank_account/?account_number=0123456789&bank_code=057

        Resolves a NUBAN account name, trying Paystack first and automatically
        falling back to Flutterwave if Paystack fails or isn't configured —
        see apps.core.bank_resolve for why a single provider isn't reliable
        enough to depend on (KYC/live-mode restrictions, rate limits, etc.).

        Security controls:
          - BankResolveRateThrottle: 20 calls/min per user (guards provider quota).
          - Strict regex validation on account_number (exactly 10 digits — CBN NUBAN)
            and bank_code (3–6 digits — CBN assigned codes). This prevents SSRF /
            parameter-injection attacks against the upstream providers.
          - Provider API keys are never returned to the client; only the resolved
            account name is forwarded.
        """
        from apps.core.bank_resolve import BankResolveError, resolve_account_name

        account_number = request.query_params.get("account_number", "").strip()
        bank_code = request.query_params.get("bank_code", "").strip()

        # ── Input validation ──────────────────────────────────────────────────
        if not account_number or not bank_code:
            return Response(
                {"error": {"message": "account_number and bank_code are required."}},
                status=400,
            )
        if not _ACCOUNT_NUMBER_RE.match(account_number):
            return Response(
                {"error": {"message": "account_number must be exactly 10 digits (CBN NUBAN format)."}},
                status=400,
            )
        if not _BANK_CODE_RE.match(bank_code):
            return Response(
                {"error": {"message": "bank_code must be 3–6 digits."}},
                status=400,
            )

        try:
            account_name = resolve_account_name(account_number, bank_code)
        except BankResolveError as exc:
            logger.warning("Bank resolve failed for %s/%s: %s", bank_code, account_number, exc)
            return Response({"error": {"message": str(exc)}}, status=502)

        return Response({
            "status": True,
            "message": "Account resolved",
            "data": {"account_number": account_number, "account_name": account_name},
        })


    # ── Partner Consent: Org-Owner Side ────────────────────────────────────────

    @action(detail=True, methods=["get"], permission_classes=[IsOwnerOrAdmin],
            url_path="partner-requests")
    def partner_requests(self, request, pk=None):
        """
        GET /tenancy/organisations/{id}/partner-requests/
        List all partner access requests for this organisation (any status).
        """
        from .serializers import PartnerAccessRequestSerializer
        org = self.get_object()
        reqs = PartnerAccessRequest.objects.filter(
            organisation=org
        ).select_related("partner__user", "reviewed_by").order_by("-created_at")
        return Response(PartnerAccessRequestSerializer(reqs, many=True).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            url_path=r"partner-requests/(?P<req_id>[^/.]+)/approve")
    def approve_partner_request(self, request, pk=None, req_id=None):
        """
        POST /tenancy/organisations/{id}/partner-requests/{req_id}/approve/
        Approve a pending partner access request.
        """
        import uuid as _uuid
        from django.utils import timezone as tz
        from .models import PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        org = self.get_object()
        try:
            req = PartnerAccessRequest.objects.select_related("partner__user").get(
                id=req_id, organisation=org
            )
        except (PartnerAccessRequest.DoesNotExist, Exception):
            return Response({"error": "Request not found."}, status=404)

        if req.status != PartnerAccessRequest.Status.PENDING:
            return Response({"error": f"Request is already {req.status}."}, status=400)

        req.status = PartnerAccessRequest.Status.APPROVED
        req.reviewed_by = request.user
        req.reviewed_at = tz.now()
        req.save(update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"])

        # Activate PartnerClientLink
        partner_profile = req.partner
        link, created = PartnerClientLink.objects.get_or_create(
            partner=partner_profile,
            organisation=org,
            defaults={"is_active": True, "is_referred": False},
        )
        if not created and not link.is_active:
            link.is_active = True
            link.save(update_fields=["is_active"])

        # Provision membership for the partner user. scope='messaging_only'
        # grants ONLY a PARTNER_CONTACT membership (in-app messaging, nothing
        # else); scope in ('operational', 'both') preserves the pre-existing
        # accountant-role provisioning behaviour unchanged.
        # Accept optional custom permissions dict from the request body
        custom_permissions = request.data.get("permissions")
        _provision_partner_membership(
            partner_profile.user, org,
            custom_permissions=custom_permissions,
            scope=req.scope,
        )

        _audit_partner_event(request, org, "partner_access_approved",
                             f"Owner {request.user.email} approved access for {partner_profile.user.email}")
        _notify_partner_of_decision(partner_profile.user, org, approved=True)
        return Response(PartnerAccessRequestSerializer(req).data)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            url_path=r"partner-requests/(?P<req_id>[^/.]+)/reject")
    def reject_partner_request(self, request, pk=None, req_id=None):
        """
        POST /tenancy/organisations/{id}/partner-requests/{req_id}/reject/
        Body: { "reason": "..." (optional) }
        Reject a pending partner access request.
        """
        from django.utils import timezone as tz
        from .serializers import PartnerAccessRequestSerializer

        org = self.get_object()
        try:
            req = PartnerAccessRequest.objects.select_related("partner__user").get(
                id=req_id, organisation=org
            )
        except (PartnerAccessRequest.DoesNotExist, Exception):
            return Response({"error": "Request not found."}, status=404)

        if req.status != PartnerAccessRequest.Status.PENDING:
            return Response({"error": f"Request is already {req.status}."}, status=400)

        reason = (request.data.get("reason") or "").strip()[:200]
        req.status = PartnerAccessRequest.Status.REJECTED
        req.rejection_reason = reason
        req.reviewed_by = request.user
        req.reviewed_at = tz.now()
        req.invite_token = None  # a rejected invite link stops working
        req.save(update_fields=["status", "rejection_reason", "reviewed_by", "reviewed_at", "invite_token", "updated_at"])

        _audit_partner_event(request, org, "partner_access_rejected",
                             f"Owner {request.user.email} rejected access for {req.partner.user.email}")
        _notify_partner_of_decision(req.partner.user, org, approved=False, reason=reason)
        return Response(PartnerAccessRequestSerializer(req).data)

    @action(detail=True, methods=["get"], permission_classes=[IsOwnerOrAdmin],
            url_path="partner-access")
    def partner_access(self, request, pk=None):
        """
        GET /tenancy/organisations/{id}/partner-access/
        List all active partner links for this organisation.
        """
        from .models import PartnerClientLink
        from .serializers import PartnerClientLinkSerializer
        org = self.get_object()
        links = PartnerClientLink.objects.filter(
            organisation=org, is_active=True
        ).select_related("partner__user")
        return Response(PartnerClientLinkSerializer(links, many=True).data)

    @action(detail=True, methods=["delete"], permission_classes=[IsOwnerOrAdmin],
            url_path=r"partner-access/(?P<link_id>[^/.]+)")
    def revoke_partner_access(self, request, pk=None, link_id=None):
        """
        DELETE /tenancy/organisations/{id}/partner-access/{link_id}/
        Revoke an active partner's access to this organisation.
        """
        from django.utils import timezone as tz
        from .models import PartnerClientLink

        org = self.get_object()
        try:
            link = PartnerClientLink.objects.select_related("partner__user").get(
                id=link_id, organisation=org, is_active=True
            )
        except PartnerClientLink.DoesNotExist:
            return Response({"error": "Partner link not found."}, status=404)

        link.is_active = False
        link.save(update_fields=["is_active"])

        # Deactivate partner's membership in this org
        Membership.objects.filter(
            user=link.partner.user, organisation=org
        ).update(is_active=False)

        # Mark the consent record as withdrawn
        PartnerAccessRequest.objects.filter(
            partner=link.partner, organisation=org, status=PartnerAccessRequest.Status.APPROVED
        ).update(status=PartnerAccessRequest.Status.WITHDRAWN, reviewed_at=tz.now())

        _audit_partner_event(request, org, "partner_access_revoked",
                             f"Owner {request.user.email} revoked access for {link.partner.user.email}")
        return Response(status=204)

    @action(detail=True, methods=["post"], permission_classes=[IsOwnerOrAdmin],
            url_path="generate-partner-invite")
    def generate_partner_invite(self, request, pk=None):
        """
        POST /tenancy/organisations/{id}/generate-partner-invite/
        Body: { "partner_email": "accountant@firm.com" (optional) }

        Client-initiated flow: generate a one-time invite token.
        Share this token with the accountant who calls POST /partner/accept-invite/.
        """
        import uuid as _uuid
        from .models import PartnerProfile, PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        org = self.get_object()
        partner_email = (request.data.get("partner_email") or "").strip().lower()

        partner_profile = None
        if partner_email:
            from django.contrib.auth import get_user_model
            User = get_user_model()
            try:
                partner_user = User.objects.get(email=partner_email)
                partner_profile = getattr(partner_user, "partner_profile", None)
            except User.DoesNotExist:
                return Response({"error": f"No user found with email {partner_email}."}, status=404)
            if not partner_profile:
                return Response({"error": f"{partner_email} does not have an active partner profile."}, status=400)

        # If no partner specified, create a generic invite (any partner can claim it)
        if partner_profile is None:
            # Create a placeholder — will be claimed when accept-invite is called
            # We store org+token but leave partner field blank via a sentinel approach:
            # We need a PartnerProfile FK — use a generic "unclaimed" token pattern.
            # For safety, we require the caller to specify the partner email.
            return Response(
                {"error": "partner_email is required. Specify the accountant's registered email address."},
                status=400,
            )

        token = _uuid.uuid4()

        # Upsert — invalidate previous unused token for this (partner, org) pair
        try:
            req, created = PartnerAccessRequest.objects.get_or_create(
                partner=partner_profile,
                organisation=org,
                defaults={
                    "status": PartnerAccessRequest.Status.PENDING,
                    "invite_token": token,
                    "invite_token_used": False,
                    "requested_by": request.user,
                },
            )
        except Exception as exc:
            logger.exception("generate_partner_invite: get_or_create failed for org=%s partner=%s", org.id, partner_email)
            return Response({"error": f"Could not create invite record: {type(exc).__name__}: {exc}"}, status=500)

        if not created:
            if req.status == PartnerAccessRequest.Status.APPROVED:
                # Only block if the PartnerClientLink actually exists — if the
                # link was never created (e.g. RLS crash), allow regeneration.
                link_exists = PartnerClientLink.objects.filter(
                    partner=partner_profile, organisation=org, is_active=True
                ).exists()
                if link_exists:
                    return Response({"error": "This partner already has access to your organisation."}, status=400)
            # Refresh the token for rejected/withdrawn/pending (or broken approved)
            req.status = PartnerAccessRequest.Status.PENDING
            req.invite_token = token
            req.invite_token_used = False
            req.rejection_reason = ""
            req.reviewed_by = None
            req.reviewed_at = None
            try:
                req.save(update_fields=[
                    "status", "invite_token", "invite_token_used",
                    "rejection_reason", "reviewed_by", "reviewed_at", "updated_at",
                ])
            except Exception as exc:
                logger.exception("generate_partner_invite: save failed for req=%s", req.id)
                return Response({"error": f"Could not update invite record: {type(exc).__name__}: {exc}"}, status=500)

        _audit_partner_event(request, org, "partner_invite_generated",
                             f"Owner {request.user.email} generated invite token for {partner_email}")
        return Response({
            "token": str(token),
            "partner_email": partner_email,
            "org_name": org.name,
            "expires": "Single-use — does not expire. Invalidated once accepted.",
        }, status=201)


# ── Partner helper utilities ────────────────────────────────────────────────────

def _provision_partner_membership(partner_user, org, custom_permissions=None, scope=None):
    """
    Create or reactivate a membership for partner_user in org.

    scope='messaging_only' provisions a PARTNER_CONTACT membership only —
    messaging access, nothing else — and returns early without touching
    ModulePermission rows (PARTNER_CONTACT never reaches module-gated
    endpoints; it sits below viewer in ROLE_HIERARCHY by construction).

    Any other scope (None, 'operational', 'both') preserves the original
    behaviour: an ACCOUNTANT membership with the standard/custom module
    permission matrix applied.

    Every path also stamps Membership.granted_scope with the incoming scope
    value (defaulting to 'operational' when scope is falsy/None, matching
    PartnerAccessRequest.Scope's own default). This is what
    IsConversationParticipant checks to deny messaging to an
    operational-scope ACCOUNTANT grant — role alone can't distinguish it from
    a messaging_only/both grant, since 'operational' also uses the ACCOUNTANT
    role for its non-messaging (payroll/salary) workflows.

    custom_permissions: optional dict {module_key: access_level} sent by the
    org owner via the approval modal. Falls back to the standard matrix if None.
    """
    from django.utils import timezone as tz

    effective_scope = scope or "operational"

    if scope == "messaging_only":
        membership, _created = Membership.objects.get_or_create(
            user=partner_user,
            organisation=org,
            defaults={
                "role": Membership.Role.PARTNER_CONTACT,
                "is_active": True,
                "joined_at": tz.now(),
                "granted_scope": effective_scope,
            },
        )
        if (
            not membership.is_active
            or membership.role != Membership.Role.PARTNER_CONTACT
            or membership.granted_scope != effective_scope
        ):
            membership.is_active = True
            membership.role = Membership.Role.PARTNER_CONTACT
            membership.granted_scope = effective_scope
            membership.save(update_fields=["is_active", "role", "granted_scope"])
        return membership

    EDIT_MODULES = {"reports", "accounting", "tax", "budget"}
    VIEW_MODULES = {
        "sales", "purchases", "bills", "expenses", "customers",
        "suppliers", "inventory", "quotes", "recurring", "payroll",
    }
    NO_ACCESS_MODULES = {"settings"}

    membership, _ = Membership.objects.get_or_create(
        user=partner_user,
        organisation=org,
        defaults={
            "role": Membership.Role.ACCOUNTANT,
            "is_active": True,
            "joined_at": tz.now(),
            "granted_scope": effective_scope,
        },
    )
    if not membership.is_active or membership.granted_scope != effective_scope:
        membership.is_active = True
        membership.role = Membership.Role.ACCOUNTANT
        membership.granted_scope = effective_scope
        membership.save(update_fields=["is_active", "role", "granted_scope"])

    if custom_permissions and isinstance(custom_permissions, dict):
        # Owner specified a custom matrix — apply it directly; force settings=none
        perm_map = {k: v for k, v in custom_permissions.items()}
        perm_map.setdefault("settings", "none")
        module_map = list(perm_map.items())
    else:
        module_map = (
            [(m, "edit") for m in EDIT_MODULES]
            + [(m, "view") for m in VIEW_MODULES]
            + [(m, "none") for m in NO_ACCESS_MODULES]
        )

    for module, level in module_map:
        ModulePermission.objects.update_or_create(
            membership=membership,
            module=module,
            defaults={"access_level": level},
        )
    return membership


def _audit_partner_event(request, org, action_label, description):
    """Log a partner consent event to the audit trail."""
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=AuditLog.UPDATE,
            user=request.user,
            organisation=org,
            model_name="PartnerAccess",
            object_id=str(org.id),
            object_repr=description,
            request=request,
        )
    except Exception:
        pass


def _notify_org_owner_of_request(org, partner_user):
    """Email the org owner when a partner requests access."""
    try:
        from django.core.mail import send_mail
        from django.conf import settings as _s
        from_email = getattr(_s, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com")
        owner = org.owner
        if not owner or not owner.email:
            return
        send_mail(
            subject=f"[Audity] Partner access request from {partner_user.email}",
            message=(
                f"Hi {owner.get_full_name() or owner.email},\n\n"
                f"{partner_user.email} has requested access to manage '{org.name}' on Audity.\n\n"
                f"Log in to your Audity account → Settings → Accountant Access to approve or reject this request.\n\n"
                f"If you did not expect this request, you can safely ignore or reject it.\n\n"
                f"— The Audity Team"
            ),
            from_email=from_email,
            recipient_list=[owner.email],
            fail_silently=True,
        )
    except Exception:
        pass


def _notify_partner_of_decision(partner_user, org, approved: bool, reason: str = ""):
    """Email the partner when their access request is approved or rejected."""
    try:
        from django.core.mail import send_mail
        from django.conf import settings as _s
        from_email = getattr(_s, "DEFAULT_FROM_EMAIL", "noreply@auditytechnologies.com")
        if approved:
            subject = f"[Audity] Access approved — {org.name}"
            body = (
                f"Hi {partner_user.get_full_name() or partner_user.email},\n\n"
                f"Your request to access '{org.name}' on Audity has been approved.\n\n"
                f"You can now view and manage this organisation from your Partner Dashboard.\n\n"
                f"— The Audity Team"
            )
        else:
            subject = f"[Audity] Access request declined — {org.name}"
            body = (
                f"Hi {partner_user.get_full_name() or partner_user.email},\n\n"
                f"Your request to access '{org.name}' on Audity has been declined.\n"
                + (f"Reason: {reason}\n\n" if reason else "\n")
                + f"If you believe this is an error, please contact the organisation directly.\n\n"
                f"— The Audity Team"
            )
        send_mail(
            subject=subject,
            message=body,
            from_email=from_email,
            recipient_list=[partner_user.email],
            fail_silently=True,
        )
    except Exception:
        pass


class MembershipViewSet(viewsets.ModelViewSet):
    """Manage members of the current organisation."""

    serializer_class = MembershipSerializer
    permission_classes = [IsAuthenticated, IsOwnerOrAdmin]
    # IsVerified enforced globally in DRF defaults; explicitly added here because
    # this viewset overrides permission_classes, which would drop the global default.

    def get_permissions(self):
        from apps.core.permissions import IsVerified
        perms = super().get_permissions()
        # Inject IsVerified so unverified users cannot manage team members
        if not any(isinstance(p, IsVerified) for p in perms):
            perms.insert(0, IsVerified())
        return perms

    def get_queryset(self):
        org = getattr(self.request, "organisation", None)
        if org is None:
            # resolve_organisation handles superusers bypassing the membership check
            from apps.tenancy.middleware import resolve_organisation
            org = resolve_organisation(self.request)
        if not org:
            return Membership.objects.none()
        return Membership.objects.filter(organisation=org).select_related("user").prefetch_related("module_permissions")

    def create(self, request, *args, **kwargs):
        # People join through an invitation or a sub-account, never a bare POST.
        return Response({"error": {"message": "Invite the person instead."}},
                        status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        refused = self._refuse_owner_change(self.get_object())
        return refused or super().destroy(request, *args, **kwargs)

    def _refuse_owner_change(self, membership):
        """The owner's membership cannot be edited or removed from the team screen."""
        if membership.role == Membership.Role.OWNER and not self.request.user.is_superuser:
            return Response(
                {"error": {"message": "The owner's membership cannot be changed or removed."}},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def update(self, request, *args, **kwargs):
        """
        PUT and PATCH /tenancy/memberships/{id}/
        Intercepts reactivation (is_active: True → False → True) and enforces
        the plan member limit so deactivated + reactivated members can never
        silently exceed the allowed seat count.
        """
        membership = self.get_object()
        refused = self._refuse_owner_change(membership)
        if refused:
            return refused

        # Role changes are an owner-only privilege — admins cannot escalate
        # their own role or anyone else's.
        if "role" in request.data:
            from apps.core.permissions import has_minimum_role
            if not request.user.is_superuser and not has_minimum_role(request.user, membership.organisation, "owner"):
                return Response(
                    {"error": {"message": "Only the organisation owner can change member roles."}},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Prevent creating a second owner — each org has exactly one.
            if request.data.get("role") == Membership.Role.OWNER:
                return Response(
                    {"error": {"message": "An organisation can only have one owner. Use the ownership transfer flow instead."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Only enforce the limit when reactivating a currently inactive member.
        reactivating = (
            not membership.is_active
            and str(request.data.get("is_active", "")).lower() in ("true", "1")
        )

        if reactivating and not request.user.is_superuser:
            org = membership.organisation
            max_members = _get_max_team_members(org)
            active_non_owner = Membership.objects.filter(
                organisation=org, is_active=True
            ).exclude(role=Membership.Role.OWNER).count()
            if active_non_owner >= max_members:
                return Response(
                    {
                        "error": {
                            "message": (
                                f"You have reached the {max_members}-member limit on your plan. "
                                "Deactivate or permanently remove another member before reactivating this one."
                            )
                        }
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return super().update(request, *args, **kwargs)

    _REPORTS_ROLES = ("manager", "accountant", "staff", "viewer")

    def _without_reports(self):
        """Active members who cannot open Reports (no 'view' or better on it)."""
        members = (self.get_queryset().filter(is_active=True, role__in=self._REPORTS_ROLES)
                   .select_related("user"))
        has = set(ModulePermission.objects.filter(
            membership__in=members, module="reports", access_level__in=("view", "write", "edit"),
        ).values_list("membership_id", flat=True))
        return [m for m in members if m.id not in has]

    @action(detail=False, methods=["get"], url_path="reports_access_gap")
    def reports_access_gap(self, request):
        """GET /tenancy/memberships/reports_access_gap/ — who cannot open Reports.

        Reports became a per-person tick. Nobody is granted it automatically;
        this lets the owner see who lost it and give it back in one tap.
        """
        return Response({"members": [
            {"id": str(m.id), "name": m.user.get_full_name() or m.user.email, "role": m.role}
            for m in self._without_reports()
        ]})

    @action(detail=False, methods=["post"], url_path="grant_reports")
    def grant_reports(self, request):
        """POST /tenancy/memberships/grant_reports/ {"membership_ids": [...]} — view-only Reports."""
        wanted = {str(i) for i in (request.data.get("membership_ids") or [])}
        granted = 0
        for m in self._without_reports():
            if str(m.id) in wanted:
                ModulePermission.objects.update_or_create(
                    membership=m, module="reports", defaults={"access_level": "view"})
                granted += 1
        return Response({"granted": granted})

    @action(detail=True, methods=["post"], url_path="set_permissions")
    def set_permissions(self, request, pk=None):
        """
        POST /tenancy/memberships/{id}/set_permissions/
        Body: { "permissions": [{ "module": "sales", "access_level": "edit" }, ...] }

        Replaces all module permissions for this membership atomically.
        Cannot modify owner memberships.
        """
        membership = self.get_object()
        if membership.role == Membership.Role.OWNER:
            return Response(
                {"error": {"message": "Cannot restrict permissions for the organisation owner."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        permissions = request.data.get("permissions", [])

        # Validate each entry
        valid_modules = {c[0] for c in ModulePermission.MODULE_CHOICES}
        valid_levels = {c[0] for c in ModulePermission.ACCESS_CHOICES}
        for p in permissions:
            if p.get("module") not in valid_modules:
                return Response(
                    {"error": {"message": f"Invalid module: {p.get('module')}"}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if p.get("access_level") not in valid_levels:
                return Response(
                    {"error": {"message": f"Invalid access_level: {p.get('access_level')}"}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Replace atomically
        membership.module_permissions.all().delete()
        ModulePermission.objects.bulk_create([
            ModulePermission(
                membership=membership,
                module=p["module"],
                access_level=p["access_level"],
            )
            for p in permissions
        ])

        membership.refresh_from_db()
        return Response(MembershipSerializer(membership).data)


class PartnerViewSet(viewsets.ViewSet):
    """
    Partner/Accountant channel endpoints.

    GET  /tenancy/partner/profile/        — get or create own partner profile
    PUT  /tenancy/partner/profile/        — update firm name, tier etc.
    GET  /tenancy/partner/clients/        — list managed client orgs
    POST /tenancy/partner/clients/        — add a client org by invite code / org_id
    DELETE /tenancy/partner/clients/{id}/ — remove a client link
    GET  /tenancy/partner/consolidated/   — aggregated dashboard across all clients
    """

    permission_classes = [IsAuthenticated]

    def _get_or_create_profile(self, request):
        """
        Return the user's PartnerProfile, creating it on first call.
        No subscription check — used only by the enrollment/profile endpoint.
        """
        from .models import PartnerProfile
        profile, _ = PartnerProfile.objects.get_or_create(
            user=request.user,
            defaults={"tier": "starter", "max_clients": 10},
        )
        return profile

    def _get_profile(self, request):
        """
        Return the user's PartnerProfile and enforce an active partner subscription.
        Raises HTTP 403 with a payment-prompt message if the trial has expired or
        no partner plan is active.  Used by all dashboard actions (clients,
        consolidated, access requests, etc.) — not by the enrollment endpoint.
        """
        from rest_framework.exceptions import PermissionDenied
        from .models import PartnerProfile

        # Must have a profile first
        try:
            profile = request.user.partner_profile
        except PartnerProfile.DoesNotExist:
            raise PermissionDenied(
                "No partner profile found. Complete enrollment to get started."
            )

        # Check subscription on the partner's OWN organisation — never on
        # request.organisation, which may be a client org the partner is currently
        # managing (X-Organisation-ID was switched by the frontend's "Manage Books"
        # flow). Using the request header org caused a spurious 403 whenever the
        # partner navigated back to their dashboard after managing a client.
        # Superusers (platform admins) are exempt from the partner-plan gate.
        if request.user.is_superuser:
            return profile

        is_partner_plan = False
        is_active = False
        try:
            from .models import Organisation as _Org
            # Check EVERY org the user owns — .first() picked an arbitrary org,
            # so a user whose first-listed org wasn't the partner one was
            # wrongly told their partner subscription had expired.
            for partner_org in _Org.objects.filter(
                owner=request.user, is_active=True
            ).select_related("subscription__plan"):
                sub = getattr(partner_org, "subscription", None)
                plan_slug = sub.plan.slug if sub and sub.plan else ""
                # Use the model property — it checks trial_end datetime, not just status string
                if plan_slug.startswith("partner-") and sub.is_active:
                    is_partner_plan = True
                    is_active = True
                    break
        except Exception:
            is_partner_plan = False
            is_active = False

        if not (is_partner_plan and is_active):
            raise PermissionDenied(
                "Your partner subscription has expired or is not active. "
                "Please subscribe to a partner plan to continue using the Partner Dashboard."
            )

        return profile

    @action(detail=False, methods=["get", "put"], url_path="profile")
    def profile(self, request):
        from .models import PartnerProfile
        from .serializers import PartnerProfileSerializer
        # Enrollment uses _get_or_create_profile — no subscription gate.
        # Any user can create/update their profile; the trial is started
        # separately by the frontend's subscriptionApi.startTrial() call.
        profile = self._get_or_create_profile(request)
        if request.method == "PUT":
            serializer = PartnerProfileSerializer(profile, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data)
        return Response(PartnerProfileSerializer(profile).data)

    def _provision_membership(self, partner_user, org, scope=None):
        """Delegate to module-level helper (defined after OrganisationViewSet)."""
        return _provision_partner_membership(partner_user, org, scope=scope)

    def _revoke_membership(self, partner_user, org):
        """Deactivate the partner's membership in the client org."""
        from .models import Membership
        Membership.objects.filter(
            user=partner_user, organisation=org
        ).update(is_active=False)

    @action(detail=False, methods=["get", "post"], url_path="clients")
    def clients(self, request):
        from .models import PartnerClientLink, Organisation
        from .serializers import PartnerClientLinkSerializer
        profile = self._get_profile(request)

        if request.method == "POST":
            org_id = request.data.get("organisation_id")
            notes = request.data.get("notes", "")
            if not org_id:
                return Response({"error": "organisation_id is required"}, status=400)
            try:
                org = Organisation.objects.get(id=org_id)
            except Organisation.DoesNotExist:
                return Response({"error": "Organisation not found"}, status=404)
            # Prevent self-linking (accountant adding their own org as a client)
            if org.owner_id == request.user.id:
                return Response(
                    {"error": "You cannot add your own organisation as a client."},
                    status=400,
                )
            # Security: require an active membership in the target org.
            # The org owner must first invite the partner before they can link it.
            membership = Membership.objects.filter(
                user=request.user, organisation=org, is_active=True
            ).first()
            if membership is None:
                return Response(
                    {"error": "You must be an invited active member of this organisation to add it as a client. Ask the organisation owner to invite you first."},
                    status=403,
                )
            if membership.role not in (
                Membership.Role.ACCOUNTANT, Membership.Role.ADMIN, Membership.Role.OWNER,
            ):
                return Response(
                    {"error": "Ask the organisation owner to give you the Accountant role first."},
                    status=403,
                )
            if not profile.can_add_client:
                return Response(
                    {"error": f"Client limit reached ({profile.max_clients}). Upgrade to Partner Pro or Agency."},
                    status=403,
                )
            with bound_to(org.id):
                return self._link_client(request, profile, org, membership, notes)

        links = []
        for org_id in tenant_ids_for("partner_links", profile.pk):
            with bound_to(org_id):
                for link in profile.clients.filter(
                    organisation_id=org_id, is_active=True
                ).select_related("organisation"):
                    links.append((link.linked_at, PartnerClientLinkSerializer(link).data))
        links.sort(key=lambda pair: pair[0], reverse=True)
        return Response([data for _, data in links])

    def _link_client(self, request, profile, org, membership, notes):
        """Create or reactivate the link, inside the client's tenant.

        The role and permissions stay exactly as the owner granted them.
        """
        from .models import PartnerClientLink
        from .serializers import PartnerClientLinkSerializer

        existing = PartnerClientLink.objects.filter(partner=profile, organisation=org).first()
        if existing and existing.is_active:
            return Response(
                {"error": f"{org.name} is already in your client portfolio."},
                status=400,
            )
        if existing:  # Previously removed — reactivate
            existing.is_active = True
            existing.notes = notes or existing.notes
            existing.save()
            link = existing
        else:
            link = PartnerClientLink.objects.create(
                partner=profile,
                organisation=org,
                notes=notes,
                is_active=True,
                is_referred=request.data.get("is_referred", True),
            )

        if membership.role == Membership.Role.ACCOUNTANT:
            if not membership.module_permissions.exists():
                # Invited with no ticks at all: give the standard accountant set.
                self._provision_membership(request.user, org)
            elif not membership.granted_scope:
                membership.granted_scope = "operational"
                membership.save(update_fields=["granted_scope"])
        return Response(PartnerClientLinkSerializer(link).data, status=201)

    @staticmethod
    def _find_own(profile, kind, model, pk):
        """This partner's row ``pk`` and the client it is locked to, or (None, None)."""
        from django.core.exceptions import ValidationError

        for org_id in tenant_ids_for(kind, profile.pk):
            with bound_to(org_id):
                try:
                    row = model.objects.select_related("organisation").filter(
                        id=pk, partner=profile, organisation_id=org_id,
                    ).first()
                except (ValueError, ValidationError):
                    break
                if row:
                    return row, org_id
        return None, None

    @action(detail=True, methods=["delete"], url_path="clients")
    def remove_client(self, request, pk=None):
        from .models import PartnerAccessRequest, PartnerClientLink
        profile = self._get_profile(request)
        link, org_id = self._find_own(profile, "partner_links", PartnerClientLink, pk)
        if link is None:
            return Response({"error": "Not found"}, status=404)
        with bound_to(org_id):
            link.is_active = False
            link.save()
            # The approval that opened this access ends with it, so either side can start again.
            PartnerAccessRequest.objects.filter(
                partner=profile, organisation=link.organisation,
                status=PartnerAccessRequest.Status.APPROVED,
            ).update(status=PartnerAccessRequest.Status.WITHDRAWN, reviewed_at=timezone.now())
            # Revoke accountant membership in client org
            self._revoke_membership(request.user, link.organisation)
        return Response(status=204)

    @action(detail=False, methods=["post"], url_path="request-access")
    def request_access(self, request):
        """
        POST /tenancy/partner/request-access/
        Body: { "organisation_id": "<uuid>", "message": "..." (optional) }

        Partner-initiated flow: send an access request to a client org owner.
        The org owner will see it in their Settings → Accountant Access tab.
        """
        from .models import PartnerAccessRequest, Organisation
        from .serializers import PartnerAccessRequestSerializer

        profile = self._get_profile(request)

        org_id = (request.data.get("organisation_id") or "").strip()
        if not org_id:
            return Response({"error": "organisation_id is required."}, status=400)

        try:
            org = Organisation.objects.get(id=org_id, is_active=True)
        except (Organisation.DoesNotExist, Exception):
            return Response({"error": "Organisation not found."}, status=404)

        # Prevent requesting access to own org
        if org.owner_id == request.user.id:
            return Response({"error": "You cannot request access to your own organisation."}, status=400)

        if not profile.can_add_client:
            return Response(
                {"error": f"Client limit reached ({profile.max_clients}). Upgrade your partner plan."},
                status=403,
            )

        message = (request.data.get("message") or "").strip()[:300]
        with bound_to(org.id):
            return self._open_request(request, profile, org, message)

    def _open_request(self, request, profile, org, message):
        from .models import PartnerAccessRequest, PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        # Upsert — if a rejected/withdrawn request exists, allow re-requesting
        existing = PartnerAccessRequest.objects.filter(partner=profile, organisation=org).first()
        if existing:
            if existing.status == PartnerAccessRequest.Status.PENDING:
                return Response({"error": "A pending request already exists for this organisation."}, status=400)
            if existing.status == PartnerAccessRequest.Status.APPROVED:
                # Only block while access is really on. An approved request left
                # next to a removed link must not stop a fresh request.
                if PartnerClientLink.objects.filter(
                    partner=profile, organisation=org, is_active=True
                ).exists():
                    return Response({"error": "Access to this organisation is already approved."}, status=400)
            # Re-open a rejected/withdrawn request
            existing.status = PartnerAccessRequest.Status.PENDING
            existing.request_message = message
            existing.rejection_reason = ""
            existing.reviewed_by = None
            existing.reviewed_at = None
            # An old unused invite link must not survive into a request that still
            # needs the owner's approval, or the partner could approve themselves.
            existing.invite_token = None
            existing.invite_token_used = False
            existing.save(update_fields=[
                "status", "request_message", "rejection_reason",
                "reviewed_by", "reviewed_at", "invite_token", "invite_token_used", "updated_at",
            ])
            _audit_partner_event(request, org, "partner_access_requested",
                                 f"Partner {request.user.email} re-requested access to {org.name}")
            return Response(PartnerAccessRequestSerializer(existing).data, status=201)

        req = PartnerAccessRequest.objects.create(
            partner=profile,
            organisation=org,
            status=PartnerAccessRequest.Status.PENDING,
            request_message=message,
            requested_by=request.user,
        )
        _audit_partner_event(request, org, "partner_access_requested",
                             f"Partner {request.user.email} requested access to {org.name}")
        _notify_org_owner_of_request(org, request.user)
        return Response(PartnerAccessRequestSerializer(req).data, status=201)

    @action(detail=False, methods=["get"], url_path="access-requests")
    def list_access_requests(self, request):
        """
        GET /tenancy/partner/access-requests/
        List all access requests made by this partner (any status).
        """
        from .models import PartnerAccessRequest
        from .serializers import PartnerAccessRequestSerializer

        profile = self._get_profile(request)
        found = []
        for org_id in tenant_ids_for("partner_requests", profile.pk):
            with bound_to(org_id):
                for req in PartnerAccessRequest.objects.filter(
                    partner=profile, organisation_id=org_id
                ).select_related("organisation", "reviewed_by"):
                    found.append((req.created_at, PartnerAccessRequestSerializer(req).data))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return Response([data for _, data in found])

    @action(detail=True, methods=["delete"], url_path="access-requests")
    def withdraw_access_request(self, request, pk=None):
        """
        DELETE /tenancy/partner/access-requests/{id}/
        Withdraw a pending request OR leave an approved access (deactivates link + membership).
        """
        from django.utils import timezone as tz
        from .models import PartnerAccessRequest, PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        profile = self._get_profile(request)
        req, org_id = self._find_own(profile, "partner_requests", PartnerAccessRequest, pk)
        if req is None:
            return Response({"error": "Request not found."}, status=404)
        with bound_to(org_id):
            return self._withdraw(request, profile, req)

    def _withdraw(self, request, profile, req):
        from django.utils import timezone as tz
        from .models import PartnerAccessRequest, PartnerClientLink

        if req.status == PartnerAccessRequest.Status.WITHDRAWN:
            return Response({"error": "Request is already withdrawn."}, status=400)

        was_approved = (req.status == PartnerAccessRequest.Status.APPROVED)
        req.status = PartnerAccessRequest.Status.WITHDRAWN
        req.reviewed_at = tz.now()
        req.save(update_fields=["status", "reviewed_at", "updated_at"])

        # Always clean up any active link/membership when withdrawing
        if was_approved or PartnerClientLink.objects.filter(
            partner=profile, organisation=req.organisation, is_active=True
        ).exists():
            PartnerClientLink.objects.filter(
                partner=profile, organisation=req.organisation
            ).update(is_active=False)
            self._revoke_membership(request.user, req.organisation)

        _audit_partner_event(request, req.organisation, "partner_access_withdrawn",
                             f"Partner {request.user.email} withdrew access from {req.organisation.name}")
        return Response(status=204)

    @action(detail=False, methods=["post"], url_path="accept-invite")
    def accept_invite(self, request):
        """
        POST /tenancy/partner/accept-invite/
        Body: { "token": "<uuid>" }

        Client-initiated flow: partner accepts an invite token generated by the org owner.
        Immediately creates PartnerClientLink + Membership without needing approval.
        """
        import uuid as _uuid
        from django.utils import timezone as tz
        from .models import PartnerAccessRequest, PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        profile = self._get_profile(request)

        raw_token = (request.data.get("token") or "").strip()
        if not raw_token:
            return Response({"error": "token is required."}, status=400)

        try:
            token = _uuid.UUID(raw_token)
        except ValueError:
            return Response({"error": "Invalid token format."}, status=400)

        with tenant_of("partner_invite_token", token):
            return self._accept_partner_invite(request, profile, token)

    def _accept_partner_invite(self, request, profile, token):
        from django.db import transaction as _tx
        from django.utils import timezone as tz
        from .models import PartnerAccessRequest, PartnerClientLink
        from .serializers import PartnerAccessRequestSerializer

        try:
            req = PartnerAccessRequest.objects.select_related("organisation").get(
                partner=profile,  # the owner made it for one named firm
                invite_token=token,
                invite_token_used=False,
                status=PartnerAccessRequest.Status.PENDING,
            )
        except PartnerAccessRequest.DoesNotExist:
            # A live invite that names someone else: say so, and leave it unused.
            if PartnerAccessRequest.objects.filter(
                invite_token=token, invite_token_used=False,
                status=PartnerAccessRequest.Status.PENDING,
            ).exists():
                return Response({"error": (
                    "This invitation was sent to a different email address. "
                    "Sign in with the email address it was sent to, then try again."
                )}, status=400)
            # Return a generic message to avoid leaking token validity
            return Response({"error": "Token not found, already used, or expired."}, status=400)

        # Prevent self-linking
        if req.organisation.owner_id == request.user.id:
            return Response({"error": "Cannot accept an invite to your own organisation."}, status=400)

        if not profile.can_add_client:
            return Response(
                {"error": f"Client limit reached ({profile.max_clients}). Upgrade your partner plan."},
                status=403,
            )

        # If there's an existing PartnerAccessRequest for this (partner, org), update it
        existing_for_partner = PartnerAccessRequest.objects.filter(
            partner=profile, organisation=req.organisation
        ).exclude(id=req.id).first()
        if existing_for_partner and existing_for_partner.status == PartnerAccessRequest.Status.APPROVED:
            return Response({"error": "You already have access to this organisation."}, status=400)

        # Mark token used and approve
        req.invite_token_used = True
        req.status = PartnerAccessRequest.Status.APPROVED
        req.reviewed_at = tz.now()
        req.requested_by = request.user
        req.save(update_fields=[
            "invite_token_used", "status", "reviewed_at", "requested_by", "updated_at",
        ])

        with _tx.atomic():
            link, created = PartnerClientLink.objects.get_or_create(
                partner=profile,
                organisation=req.organisation,
                defaults={"is_active": True, "is_referred": False},
            )
            if not created and not link.is_active:
                link.is_active = True
                link.save(update_fields=["is_active"])

        self._provision_membership(request.user, req.organisation, scope=req.scope)

        _audit_partner_event(request, req.organisation, "partner_access_approved_via_token",
                             f"Partner {request.user.email} accepted invite to {req.organisation.name}")
        return Response(PartnerAccessRequestSerializer(req).data, status=200)

    @action(detail=False, methods=["get"], url_path="consolidated")
    def consolidated(self, request):
        """
        Aggregated metrics across all managed client organisations.
        Returns a summary per client + totals.
        """
        from apps.inventory.models import Product
        from apps.customers.models import Customer
        from apps.reports.services import ReportService, _ledger_pnl, _sales_not_in_books

        profile = self._get_profile(request)

        # Only include orgs where the partner's Membership is still active.
        # PartnerClientLink.is_active controls the portfolio link but doesn't
        # automatically revoke the Membership row — we re-check both here so
        # a manually deactivated membership doesn't grant continued data access.
        # A messaging-only grant gives no right to the client's figures.
        active_member_org_ids = {
            str(i) for i in Membership.objects.filter(user=request.user, is_active=True)
            .exclude(role=Membership.Role.PARTNER_CONTACT)
            .values_list("organisation_id", flat=True)
        }
        org_ids = [
            oid for oid in tenant_ids_for("partner_links", profile.pk)
            if oid in active_member_org_ids
        ]

        today = timezone.localdate()          # the Nigerian day, as on every report
        month_start = today.replace(day=1)

        clients_data = []
        totals = {"total_revenue": 0, "total_outstanding": 0, "total_customers": None, "total_products": None}
        money = []                            # (currency, net sales, owed) per client we may total

        def add(link):
            org = link.organisation
            oid = org.id

            # Sales figures only where the owner gave this accountant sales access.
            # "None" (or no tick at all) means no sales numbers, here or anywhere.
            sales_hidden = _effective_module_level(request.user, org, "sales") == "none"
            if sales_hidden:
                revenue = outstanding = overdue_count = not_in_books = None
            else:
                # Net sales this month: excl. VAT, after returns, from the client's own books.
                revenue = _ledger_pnl(org, month_start, today)["sales"]
                not_in_books = _sales_not_in_books(org)
                # Customers owe: the same figure as the client's AR Aging, incl. VAT.
                aging = ReportService.ar_aging(org, as_of=today)
                outstanding = aging["total_outstanding"]
                overdue_count = sum(1 for i in aging["invoices"] if i["days_overdue"] > 0)

            # Counts follow the same ticks as the screens they summarise: no access
            # to Customers (or Inventory) means no figure is sent at all.
            customers = products = None
            if _effective_module_level(request.user, org, "customers") != "none":
                customers = Customer.objects.filter(organisation=oid, is_active=True).count()
                totals["total_customers"] = (totals["total_customers"] or 0) + customers
            if _effective_module_level(request.user, org, "inventory") != "none":
                products = Product.objects.filter(organisation=oid, is_active=True).count()
                totals["total_products"] = (totals["total_products"] or 0) + products

            clients_data.append({
                "link_id": str(link.id),
                "org_id": str(oid),
                "org_name": org.name,
                "org_currency": org.currency,
                "plan": (lambda s: s.plan.name if s and s.plan else "Unknown")(getattr(org, "subscription", None)),
                "sales_hidden": sales_hidden,
                "revenue_this_month": None if sales_hidden else float(revenue),
                "outstanding_balance": None if sales_hidden else float(outstanding),
                "overdue_count": overdue_count,
                "sales_not_in_books": not_in_books,
                "total_customers": customers,
                "total_products": products,
                "linked_at": link.linked_at.strftime("%Y-%m-%d"),
            })
            if not sales_hidden:
                money.append((org.currency, revenue, outstanding))

        for org_id in org_ids:
            with bound_to(org_id):
                link = profile.clients.filter(
                    organisation_id=org_id, is_active=True
                ).select_related("organisation").first()
                if link:
                    add(link)

        # Different currencies are never added together; no sales access anywhere means no figure.
        currencies = {currency for currency, _, _ in money}
        totals["mixed_currencies"] = len(currencies) > 1
        totals["currency"] = next(iter(currencies)) if len(currencies) == 1 else None
        if len(currencies) > 1 or (clients_data and not money):
            totals["total_revenue"] = totals["total_outstanding"] = None
        else:
            totals["total_revenue"] = float(sum(revenue for _, revenue, _ in money))
            totals["total_outstanding"] = float(sum(owed for _, _, owed in money))

        if not clients_data:
            return Response({"clients": [], "totals": {
                **totals, "total_customers": 0, "total_products": 0, "client_count": 0}})

        totals["client_count"] = len(clients_data)
        return Response({"clients": clients_data, "totals": totals})

    # ── Commission credit wallet ───────────────────────────────────────────────

    @action(detail=False, methods=["get"], url_path="commission")
    def commission(self, request):
        """
        GET /tenancy/partner/commission/
        Returns available balance, pending balance, lifetime earned, and ledger history.
        """
        from .models import CommissionLedger
        from .commission_service import CommissionService

        profile = self._get_profile(request)

        ledger_qs = CommissionLedger.objects.filter(
            partner_profile=profile
        ).select_related("client_org").order_by("-created_at")[:50]

        ledger = [
            {
                "id": str(e.id),
                "date": e.created_at.strftime("%Y-%m-%d"),
                "event_type": e.event_type,
                "client_org_name": e.client_org.name if e.client_org else None,
                "commission_amount": float(e.commission_amount),
                "currency": e.currency,
                "status": e.status,
                "reference": e.reference,
            }
            for e in ledger_qs
        ]

        return Response({
            "available_balance": float(CommissionService.available_balance(profile)),
            "pending_balance":   float(CommissionService.pending_balance(profile)),
            "lifetime_earned":   float(CommissionService.lifetime_earned(profile)),
            "currency": "NGN",
            "ledger": ledger,
        })

    @action(detail=False, methods=["post"], url_path="commission/apply")
    def commission_apply(self, request):
        """
        POST /tenancy/partner/commission/apply/
        Body: { "subscription_id": "<uuid>", "amount_to_apply": "22500.00" }

        Atomically deducts credits from the partner's confirmed balance and
        applies them to the given subscription. Returns path A/B/C and remainder.
        """
        from decimal import Decimal, InvalidOperation
        from django.db import transaction as _tx
        import uuid
        from apps.subscriptions.models import PaymentHistory, Subscription
        from apps.subscriptions.services import SubscriptionService
        from .commission_service import CommissionService
        from .models import PartnerClientLink

        profile = self._get_profile(request)
        org = _get_or_resolve_org(request)

        sub_id = request.data.get("subscription_id", "")
        raw_amount = request.data.get("amount_to_apply", "")

        if not sub_id or not raw_amount:
            return Response({"error": "subscription_id and amount_to_apply are required."}, status=400)

        try:
            amount = Decimal(str(raw_amount)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return Response({"error": "Invalid amount_to_apply."}, status=400)

        if amount <= 0:
            return Response({"error": "amount_to_apply must be positive."}, status=400)

        try:
            sub = Subscription.objects.select_related("plan").get(id=sub_id)
        except Subscription.DoesNotExist:
            return Response({"error": "Subscription not found."}, status=404)

        # The subscription must be the partner's own business, or belong to a
        # client this partner is linked to. Never skipped, even with no business header.
        target_org = None
        if org is not None and str(getattr(org, "subscription_id", "") or "") == str(sub.id):
            # The header business: only its owner or an admin may spend on it.
            with bound_to(org.id):
                if request.user.is_superuser or has_minimum_role(request.user, org, "admin"):
                    target_org = org
        else:
            for client_id in tenant_ids_for("partner_links", profile.pk):
                with bound_to(client_id):
                    link = PartnerClientLink.objects.select_related("organisation").filter(
                        partner=profile, organisation_id=client_id, is_active=True,
                        organisation__subscription_id=sub.id,
                    ).first()
                    if link is not None:
                        target_org = link.organisation
                        break
        if target_org is None:
            return Response({"error": "Subscription does not belong to your organisation or one of your clients."}, status=403)

        available = CommissionService.available_balance(profile)
        plan_price = Decimal(str(sub.plan.price))
        apply_amount = min(amount, available, plan_price)

        if apply_amount <= 0 or available <= 0:
            return Response({"error": "No confirmed credits available to apply."}, status=400)

        remainder = max(plan_price - apply_amount, Decimal("0"))
        idempotency_key = f"CREDIT-{sub.id}-{request.user.id}"

        try:
            with _tx.atomic():
                recorded = CommissionService.apply_credit(
                    partner_profile=profile,
                    subscription=sub,
                    amount=apply_amount,
                    idempotency_key=idempotency_key,
                )
                if not recorded:
                    return Response(
                        {"error": "Credits have already been applied to this subscription."},
                        status=409,
                    )
                # Path A — fully covered: activate subscription directly
                if remainder == 0:
                    SubscriptionService.upgrade_plan(target_org, sub.plan)
                    # Record that the credit paid for this period (amount 0: no
                    # money moved), so it is not taken off a later checkout.
                    with bound_to(target_org.id):
                        PaymentHistory.objects.create(
                            kind=PaymentHistory.Kind.SUBSCRIPTION,
                            organisation=target_org,
                            subscription=target_org.subscription,
                            provider="commission_credit",
                            provider_payment_id=f"CREDIT-PAID-{uuid.uuid4().hex[:16].upper()}",
                            expected_amount=apply_amount,
                            amount=Decimal("0"),
                            status=PaymentHistory.Status.SUCCEEDED,
                            description="Paid with commission credit",
                        )
                    path = "A"
                else:
                    path = "B"
        except ValueError as e:
            return Response({"error": str(e)}, status=400)

        new_balance = float(CommissionService.available_balance(profile))
        return Response({
            "applied": float(apply_amount),
            "remainder": float(remainder),
            "new_balance": new_balance,
            "path": path,
            "message": (
                "Subscription renewed using credits — no payment needed."
                if path == "A"
                else f"₦{apply_amount:,.2f} credits applied. Pay ₦{remainder:,.2f} via Paystack to complete."
            ),
        })


# ─── Partner Invoices ─────────────────────────────────────────────────────────

class PartnerInvoiceSerializer(drf_serializers.ModelSerializer):
    items = drf_serializers.SerializerMethodField()
    client_org_name = drf_serializers.CharField(source="client_org.name", read_only=True)

    class Meta:
        from .models import PartnerInvoice
        model = PartnerInvoice
        fields = [
            "id", "invoice_number", "client_org", "client_org_name",
            "status", "issue_date", "due_date", "currency",
            "subtotal", "tax_rate", "tax_amount", "total",
            "paid_at", "payment_method", "notes",
            "items", "created_at",
        ]
        read_only_fields = ["id", "invoice_number", "created_at"]

    def get_items(self, obj):
        return [
            {
                "id": str(i.id),
                "description": i.description,
                "quantity": float(i.quantity),
                "unit_price": float(i.unit_price),
                "total": float(i.total),
                "sort_order": i.sort_order,
            }
            for i in obj.items.all()
        ]


class PartnerInvoiceViewSet(viewsets.ViewSet):
    """
    CRUD + actions for partner-issued professional-services invoices.

    GET    /tenancy/partner-invoices/           — list own invoices
    POST   /tenancy/partner-invoices/           — create invoice + items
    GET    /tenancy/partner-invoices/{id}/      — retrieve
    PATCH  /tenancy/partner-invoices/{id}/      — update (draft only)
    POST   /tenancy/partner-invoices/{id}/send/ — email PDF to client
    POST   /tenancy/partner-invoices/{id}/mark_paid/ — mark as paid
    POST   /tenancy/partner-invoices/{id}/void/ — void
    """

    permission_classes = [IsAuthenticated]

    def _get_profile(self, request):
        from .models import PartnerProfile
        from rest_framework.exceptions import PermissionDenied
        try:
            return request.user.partner_profile
        except PartnerProfile.DoesNotExist:
            raise PermissionDenied("Partner profile not found.")

    def _get_invoice(self, request, pk):
        from .models import PartnerInvoice
        profile = self._get_profile(request)
        try:
            return PartnerInvoice.objects.select_related("client_org", "partner_profile").prefetch_related("items").get(
                id=pk, partner_profile=profile
            )
        except PartnerInvoice.DoesNotExist:
            from rest_framework.exceptions import NotFound
            raise NotFound("Invoice not found.")

    def list(self, request):
        from .models import PartnerInvoice
        profile = self._get_profile(request)
        status_filter = request.query_params.get("status")
        qs = PartnerInvoice.objects.filter(partner_profile=profile).select_related("client_org").prefetch_related("items")
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response(PartnerInvoiceSerializer(qs, many=True).data)

    def create(self, request):
        from decimal import Decimal
        from .models import PartnerInvoice, PartnerInvoiceItem, PartnerClientLink
        profile = self._get_profile(request)

        client_org_id = request.data.get("client_org")
        if not client_org_id:
            return Response({"error": "client_org is required."}, status=400)

        # Security: client_org must be a managed client
        managed = str(client_org_id) in tenant_ids_for("partner_links", profile.pk)
        if managed:
            with bound_to(client_org_id):
                managed = PartnerClientLink.objects.filter(
                    partner=profile, organisation_id=client_org_id, is_active=True
                ).exists()
        if not managed:
            return Response({"error": "This organisation is not in your managed client portfolio."}, status=403)

        from .models import Organisation
        try:
            client_org = Organisation.objects.get(id=client_org_id)
        except Organisation.DoesNotExist:
            return Response({"error": "Organisation not found."}, status=404)

        items_data = request.data.get("items", [])
        subtotal = sum(Decimal(str(i.get("quantity", 1))) * Decimal(str(i.get("unit_price", 0))) for i in items_data)
        tax_rate = Decimal(str(request.data.get("tax_rate", "0")))
        tax_amount = (subtotal * tax_rate / Decimal("100")).quantize(Decimal("0.01"))
        total = subtotal + tax_amount

        invoice = PartnerInvoice.objects.create(
            partner_profile=profile,
            client_org=client_org,
            status=request.data.get("status", PartnerInvoice.Status.DRAFT),
            issue_date=request.data.get("issue_date"),
            due_date=request.data.get("due_date"),
            currency=request.data.get("currency", "NGN"),
            subtotal=subtotal,
            tax_rate=tax_rate,
            tax_amount=tax_amount,
            total=total,
            notes=request.data.get("notes", ""),
        )

        for idx, item in enumerate(items_data):
            qty = Decimal(str(item.get("quantity", 1)))
            price = Decimal(str(item.get("unit_price", 0)))
            PartnerInvoiceItem.objects.create(
                invoice=invoice,
                description=item.get("description", ""),
                quantity=qty,
                unit_price=price,
                sort_order=idx,
            )

        return Response(PartnerInvoiceSerializer(invoice).data, status=201)

    def retrieve(self, request, pk=None):
        invoice = self._get_invoice(request, pk)
        return Response(PartnerInvoiceSerializer(invoice).data)

    def partial_update(self, request, pk=None):
        from decimal import Decimal
        from .models import PartnerInvoiceItem
        invoice = self._get_invoice(request, pk)
        if invoice.status not in (invoice.Status.DRAFT,):
            return Response({"error": "Only draft invoices can be edited."}, status=400)

        for field in ["issue_date", "due_date", "notes", "currency"]:
            if field in request.data:
                setattr(invoice, field, request.data[field])

        if "tax_rate" in request.data:
            invoice.tax_rate = Decimal(str(request.data["tax_rate"]))

        if "items" in request.data:
            invoice.items.all().delete()
            subtotal = Decimal("0")
            for idx, item in enumerate(request.data["items"]):
                qty = Decimal(str(item.get("quantity", 1)))
                price = Decimal(str(item.get("unit_price", 0)))
                subtotal += qty * price
                PartnerInvoiceItem.objects.create(
                    invoice=invoice,
                    description=item.get("description", ""),
                    quantity=qty,
                    unit_price=price,
                    sort_order=idx,
                )
            invoice.subtotal = subtotal
            invoice.tax_amount = (subtotal * invoice.tax_rate / Decimal("100")).quantize(Decimal("0.01"))
            invoice.total = invoice.subtotal + invoice.tax_amount

        invoice.save()
        invoice.refresh_from_db()
        return Response(PartnerInvoiceSerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="send")
    def send_invoice(self, request, pk=None):
        """Email the invoice PDF to the client org's contact email."""
        import smtplib
        import ssl
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        invoice = self._get_invoice(request, pk)
        if invoice.status == invoice.Status.VOID:
            return Response({"error": "Cannot send a voided invoice."}, status=400)

        recipient_email = invoice.client_org.email
        if not recipient_email:
            return Response({"error": "Client organisation has no email address configured."}, status=400)

        # Build plain-text email body (PDF generation would be added here in production)
        subject = f"Invoice {invoice.invoice_number} from {invoice.partner_profile.firm_name or 'Your Accountant'}"
        body = (
            f"Dear {invoice.client_org.name},\n\n"
            f"Please find attached invoice {invoice.invoice_number} for ₦{invoice.total:,.2f}.\n"
            f"Due date: {invoice.due_date}\n\n"
            f"Thank you for your business.\n\n"
            f"— {invoice.partner_profile.firm_name or request.user.get_full_name()}"
        )

        # Send with the partner's own email settings. They are tenant data, so
        # load them inside the partner's business (a plain attribute read on this
        # route found nothing, and the invoice was marked sent without an email).
        # request.organisation is only filled in once a permission class asks for it,
        # and this route has none, so resolve it here.
        # Only a business the partner owns may send: a client's email account is
        # theirs, even if the partner is a member there and names it in the header.
        sender_org = _get_or_resolve_org(request)
        if sender_org is not None and sender_org.owner_id != request.user.id:
            sender_org = Organisation.objects.filter(owner=request.user, is_active=True).first()
        smtp_config = None
        if sender_org is not None:
            with bound_to(sender_org.id):
                smtp_config = EmailConfig.objects.filter(organisation_id=sender_org.id, is_active=True).first()
        if smtp_config is None:
            return Response({
                "error": "Email is not set up for your business, so this invoice was not sent. "
                         "Set up your email settings first, or download the invoice and send it yourself.",
            }, status=400)

        try:
            context = ssl.create_default_context()
            msg = MIMEMultipart()
            msg["From"] = f"{smtp_config.from_name} <{smtp_config.from_email}>"
            msg["To"] = recipient_email
            msg["Subject"] = subject
            msg.attach(MIMEText(body, "plain"))
            with smtplib.SMTP(smtp_config.smtp_host, smtp_config.smtp_port) as server:
                if smtp_config.use_tls:
                    server.starttls(context=context)
                pwd = smtp_config.smtp_password if smtp_config.smtp_password else ""
                server.login(smtp_config.smtp_username, pwd)
                server.sendmail(smtp_config.from_email, recipient_email, msg.as_string())
        except Exception as e:
            logger.warning("Failed to send partner invoice email: %s", e)
            return Response({"error": f"Email delivery failed: {e}"}, status=500)

        invoice.status = invoice.Status.SENT
        invoice.save(update_fields=["status", "updated_at"])
        return Response({"message": f"Invoice sent to {recipient_email}."})

    @action(detail=True, methods=["post"], url_path="mark_paid")
    def mark_paid(self, request, pk=None):
        from django.utils import timezone as tz
        invoice = self._get_invoice(request, pk)
        if invoice.status == invoice.Status.VOID:
            return Response({"error": "Cannot mark a voided invoice as paid."}, status=400)
        invoice.status = invoice.Status.PAID
        invoice.paid_at = tz.now()
        invoice.payment_method = request.data.get("payment_method", "bank_transfer")
        invoice.save(update_fields=["status", "paid_at", "payment_method", "updated_at"])
        return Response(PartnerInvoiceSerializer(invoice).data)

    @action(detail=True, methods=["post"], url_path="void")
    def void_invoice(self, request, pk=None):
        invoice = self._get_invoice(request, pk)
        if invoice.status == invoice.Status.PAID:
            return Response({"error": "Cannot void a paid invoice."}, status=400)
        invoice.status = invoice.Status.VOID
        invoice.save(update_fields=["status", "updated_at"])
        return Response(PartnerInvoiceSerializer(invoice).data)


# ─── White-label ──────────────────────────────────────────────────────────────

class WhiteLabelViewSet(viewsets.ViewSet):
    """
    GET  /tenancy/white-label/              — public branding lookup (no auth, by domain param)
    GET  /tenancy/partner/white-label/      — get own config
    PUT  /tenancy/partner/white-label/      — save config (Agency only)
    POST /tenancy/partner/white-label/verify_domain/ — DNS TXT verification
    """

    permission_classes = [IsAuthenticated]

    def _get_or_create_config(self, request):
        from .models import WhiteLabelConfig, PartnerProfile
        try:
            profile = request.user.partner_profile
        except PartnerProfile.DoesNotExist:
            if request.user.is_superuser:
                profile, _ = PartnerProfile.objects.get_or_create(
                    user=request.user,
                    defaults={"tier": PartnerProfile.Tier.AGENCY},
                )
            else:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied("Partner profile not found.")
        config, _ = WhiteLabelConfig.objects.get_or_create(partner_profile=profile)
        return config

    def _assert_agency(self, request):
        if request.user.is_superuser:
            return
        from rest_framework.exceptions import PermissionDenied
        org = getattr(request, "organisation", None)
        sub = getattr(org, "subscription", None) if org else None
        features = sub.plan.features if sub and sub.plan else {}
        if not features.get("custom_branding"):
            raise PermissionDenied("White-label domain configuration requires the Agency plan.")

    @action(detail=False, methods=["get", "put"], url_path="white-label")
    def white_label(self, request):
        from .models import WhiteLabelConfig
        config = self._get_or_create_config(request)

        if request.method == "PUT":
            self._assert_agency(request)
            for field in ["brand_name", "logo_url", "favicon_url", "primary_color", "login_tagline"]:
                if field in request.data:
                    setattr(config, field, request.data[field])
            # Domain change triggers new token + resets verification (handled in model.save)
            if "custom_domain" in request.data:
                config.custom_domain = request.data["custom_domain"] or None
            config.save()

        return Response({
            "id": str(config.id),
            "custom_domain": config.custom_domain,
            "is_domain_verified": config.is_domain_verified,
            "verification_token": config.verification_token,
            "ssl_active": config.ssl_active,
            "brand_name": config.brand_name,
            "logo_url": config.logo_url,
            "favicon_url": config.favicon_url,
            "primary_color": config.primary_color,
            "login_tagline": config.login_tagline,
            "dns_instructions": (
                {
                    "txt_name": f"_audity-verify.{config.custom_domain}",
                    "txt_value": config.verification_token,
                    "cname_name": config.custom_domain,
                    "cname_value": "app.audity.ng",
                }
                if config.custom_domain else None
            ),
        })

    @action(detail=False, methods=["post"], url_path="white-label/verify_domain")
    def verify_domain(self, request):
        """
        POST /tenancy/partner/white-label/verify_domain/
        Performs DNS TXT lookup to confirm ownership.
        Rate-limited to 5 attempts/hour per partner.
        """
        import dns.resolver
        config = self._get_or_create_config(request)
        self._assert_agency(request)

        if not config.custom_domain:
            return Response({"error": "No custom domain configured."}, status=400)
        if config.is_domain_verified:
            return Response({"message": "Domain is already verified.", "is_domain_verified": True})

        txt_name = f"_audity-verify.{config.custom_domain}"
        try:
            answers = dns.resolver.resolve(txt_name, "TXT", lifetime=10)
            found_tokens = [
                rdata.strings[0].decode("utf-8", errors="ignore")
                for rdata in answers
                for _ in [None]
            ]
        except Exception as e:
            return Response({
                "error": f"DNS lookup failed: {e}. Ensure the TXT record has been added and propagated."
            }, status=400)

        if config.verification_token in found_tokens:
            config.is_domain_verified = True
            config.save(update_fields=["is_domain_verified", "updated_at"])
            return Response({"message": "Domain verified successfully.", "is_domain_verified": True})

        return Response({
            "error": "Verification token not found in DNS TXT records. "
                     "Ensure the record has propagated (can take up to 48 hours).",
            "expected_txt_name": txt_name,
            "expected_txt_value": config.verification_token,
        }, status=400)


class PublicWhiteLabelView(drf_serializers.Serializer):
    """
    GET /tenancy/white-label/?domain=<hostname>
    No authentication required. Returns public branding fields for the given domain.
    Used by the frontend on initial load to detect white-label context.
    """
    pass


from rest_framework.views import APIView
from rest_framework.permissions import AllowAny


class PublicBrandingView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        from .models import WhiteLabelConfig
        domain = request.query_params.get("domain", "").strip().lower()
        if not domain:
            return Response(None)
        try:
            config = WhiteLabelConfig.objects.get(
                custom_domain=domain,
                is_domain_verified=True,
                ssl_active=True,
            )
        except WhiteLabelConfig.DoesNotExist:
            return Response(None)

        return Response({
            "brand_name": config.brand_name,
            "logo_url": config.logo_url,
            "favicon_url": config.favicon_url,
            "primary_color": config.primary_color,
            "login_tagline": config.login_tagline,
        })
