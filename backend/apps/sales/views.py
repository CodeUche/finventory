"""Sales ViewSets."""

from decimal import Decimal
import logging
import datetime
import django_filters
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core.idempotency import IdempotencyMixin
from apps.core.mixins import ExportMixin, TenantFilterMixin
from apps.core.permissions import IsStaff, IsOwnerOrAdmin, has_minimum_role, plan_requires
from apps.core.permissions import requires_module
# The owner's per-person ticks, enforced server-side (H-2). Mirrors
# useModuleAccess.ts: owners and admins bypass; for everyone else no
# record means no access, and only what was granted is granted.
_ModAccess_sales = requires_module("sales")
# Recurring invoices are a separate tick in the UI (Sidebar + ModuleRoute),
# so the server asks for the same key rather than lumping them under sales.
_ModAccess_recurring = requires_module("recurring")

from apps.core.throttles import ExemptibleUserRateThrottle, FinancialWriteThrottle

_PlanRecurring = plan_requires('recurring')
from apps.customers.models import Customer
from apps.inventory.models import Product, Warehouse

logger = logging.getLogger(__name__)

from .models import Invoice, InvoiceFolder, Location, RecurringInvoice, SaleItem, SalePayment, SaleReturn
from .serializers import (
    CreateSaleSerializer,
    InvoiceFolderSerializer,
    InvoiceSerializer,
    LocationSerializer,
    RecordPaymentSerializer,
    SalePaymentSerializer,
    RecurringInvoiceSerializer,
    SaleReturnSerializer,
    ProcessReturnSerializer,
)
from .services import SaleService

import uuid as _uuid
from apps.accounting.exceptions import GLAccountNotConfigured, PeriodLockedError


def _create_wht_spec(d):
    """The WHT fields of a new-sale request as one spec (None when the customer withheld nothing)."""
    from .withholding import make_spec
    return make_spec(
        wht_rate_id=d.get("wht_rate_id"), rate_percent=d.get("wht_rate_percent"),
        amount=d.get("wht_amount"), certificate_reference=d.get("wht_certificate_reference", ""),
        payer_tin=d.get("wht_payer_tin", ""),
        payment_type=d.get("wht_payment_type") or None, payee_type=d.get("wht_payee_type"))


def _user_facing(exc) -> bool:
    """Exceptions whose text is written for the person using the screen."""
    return isinstance(exc, (ValueError, DjangoValidationError, PermissionDenied,
                            PeriodLockedError, GLAccountNotConfigured))


def _error_response(exc, what, status_code=422):
    """The person's own mistake (a refusal we wrote) is explained; anything else
    gets a generic line and an id to quote, with the detail kept in the log."""
    if _user_facing(exc):
        msg = "; ".join(exc.messages) if isinstance(exc, DjangoValidationError) else str(exc)
        return Response({"error": msg}, status=status_code)
    error_id = _uuid.uuid4().hex[:10]
    logger.error("[%s] could not %s: %s", error_id, what, exc, exc_info=exc)
    return Response(
        {"error": f"Could not {what}. Please try again; if it keeps happening quote reference {error_id}.",
         "error_id": error_id},
        status=status_code,
    )


_FIELD_LABELS = {
    "unit_price": "unit price", "quantity": "quantity", "discount_percent": "discount",
    "tax_rate": "tax rate", "product_id": "product", "warehouse_id": "warehouse",
    "customer_id": "customer", "payment_method": "payment method", "amount_paid": "amount paid",
    "shipping_amount": "delivery charge", "adjustment_amount": "adjustment", "due_date": "due date",
    "issue_date": "issue date", "items": "items",
}


def _plain_detail(field, detail):
    """One DRF validation error in plain words (codes first, then DRF's own text)."""
    code = getattr(detail, "code", "")
    label = _FIELD_LABELS.get(field, str(field).replace("_", " "))
    if field == "unit_price" and code == "min_value":
        return "The unit price cannot be negative."
    if field == "quantity" and code in ("min_value", "invalid"):
        return "The quantity must be greater than zero."
    if field in ("discount_percent", "tax_rate") and code in ("min_value", "max_value"):
        return f"The {label} must be between 0 and 100."
    if code in ("required", "null"):
        return f"The {label} is required."
    text = str(detail).replace(chr(39), "")
    if code in ("invalid", "does_not_exist") and text.lower().startswith(("a valid", "not a valid", "enter a valid", "must be a valid", "invalid pk", "\"")):
        return f"The {label} is not valid."
    return f"{label.capitalize()}: {str(detail).replace(chr(39), '')}"


def _plain_validation_errors(errors, field="", line=None):
    """Flatten DRF serializer errors (nested dicts / per-line lists) into plain
    sentences; the line number is added when a sale has several lines."""
    out = []
    if isinstance(errors, dict):
        for key, val in errors.items():
            out += _plain_validation_errors(val, key, line)
    elif isinstance(errors, list):
        if errors and all(isinstance(e, (dict, list)) for e in errors if e) and field in ("items", ""):
            for idx, e in enumerate(errors, start=1):
                if e:
                    out += _plain_validation_errors(e, field, idx if len(errors) > 1 else None)
        else:
            for e in errors:
                if isinstance(e, (dict, list)):
                    out += _plain_validation_errors(e, field, line)
                else:
                    msg = _plain_detail(field, e)
                    out.append(f"Line {line}: {msg}" if line else msg)
    else:
        msg = _plain_detail(field, errors)
        out.append(f"Line {line}: {msg}" if line else msg)
    return out


def _create_audit_changes(invoice):
    """What the audit log records when an invoice is raised: the number plus every
    discretionary money decision (adjustment, discounts, price overrides)."""
    changes = {"invoice_number": {"old": None, "new": invoice.invoice_number}}
    if invoice.adjustment_amount:
        changes["adjustment_amount"] = {"old": None, "new": str(invoice.adjustment_amount)}
    if invoice.discount_amount:
        changes["discount_amount"] = {"old": None, "new": str(invoice.discount_amount)}
    if invoice.shipping_amount:
        changes["shipping_amount"] = {"old": None, "new": str(invoice.shipping_amount)}
    overrides, discounts = [], []
    for it in invoice.items.select_related("product"):
        if not it.modifiers and it.unit_price != it.product.selling_price:
            overrides.append({"product": it.product.name, "sku": it.product.sku,
                              "list_price": str(it.product.selling_price),
                              "unit_price": str(it.unit_price), "quantity": str(it.quantity)})
        if it.discount_percent:
            discounts.append({"product": it.product.name, "sku": it.product.sku,
                              "discount_percent": str(it.discount_percent),
                              "discount_amount": str(it.discount_amount)})
    if overrides:
        changes["price_overrides"] = {"old": None, "new": overrides}
    if discounts:
        changes["line_discounts"] = {"old": None, "new": discounts}
    return changes


def _email_summary_rows(invoice) -> list:
    """The money rows under the items in an emailed invoice. They add up to the total:
    subtotal - discount +/- discount or extra charge + VAT + delivery (with its VAT)."""
    d = lambda v: Decimal(str(v or 0))
    subtotal, discount = d(invoice.subtotal), d(invoice.discount_amount)
    adjustment, total = d(invoice.adjustment_amount), d(invoice.total_amount)
    delivery = d(invoice.shipping_amount) + d(invoice.shipping_tax_amount)
    vat_added = total - (subtotal - discount + adjustment + delivery)
    goods_vat = d(invoice.tax_amount) - d(invoice.shipping_tax_amount)

    rows = [("Subtotal", subtotal)]
    if discount:
        rows.append(("Item discounts", -discount))
    if adjustment:
        rows.append(("Discount" if adjustment < 0 else "Extra charge", adjustment))
    if vat_added:
        rows.append(("VAT", vat_added))
    if delivery:
        rows.append(("Delivery", delivery))
    rows.append(("Total", total))
    if goods_vat - vat_added > 0:
        rows.append(("VAT included in prices", goods_vat - vat_added))
    return rows


def _within_daily_email_cap(org) -> bool:
    """Per-organisation daily cap on invoice e-mails (INVOICE_EMAIL_DAILY_CAP_PER_ORG,
    default 200). Counts attempts in the shared cache; fails open if the cache is down."""
    from django.conf import settings
    from django.core.cache import cache
    cap = int(getattr(settings, "INVOICE_EMAIL_DAILY_CAP_PER_ORG", 200))
    key = f"invoice-email-cap:{org.id}:{timezone.localdate().isoformat()}"
    try:
        cache.add(key, 0, 60 * 60 * 25)
        return cache.incr(key) <= cap
    except Exception:
        return True


class InvoiceFilter(django_filters.FilterSet):
    status = django_filters.ChoiceFilter(choices=Invoice.Status.choices)
    customer = django_filters.UUIDFilter()
    date_from = django_filters.DateFilter(field_name="issue_date", lookup_expr="gte")
    date_to = django_filters.DateFilter(field_name="issue_date", lookup_expr="lte")
    min_amount = django_filters.NumberFilter(field_name="total_amount", lookup_expr="gte")
    max_amount = django_filters.NumberFilter(field_name="total_amount", lookup_expr="lte")
    # "Refunds pending at provider": invoices with a refund still waiting to be confirmed (or failed)
    refund_pending = django_filters.BooleanFilter(method="filter_refund_pending")
    approval_pending = django_filters.BooleanFilter(method="filter_approval_pending")

    def filter_refund_pending(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(refund_payouts__status__in=("pending", "failed")).distinct()

    def filter_approval_pending(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(refund_requests__status="pending", refund_requests__expires_at__gt=timezone.now()).distinct()

    class Meta:
        model = Invoice
        fields = ["status", "customer", "payment_method"]


class InvoiceViewSet(IdempotencyMixin, ExportMixin, TenantFilterMixin, viewsets.ModelViewSet):
    idempotent_actions = ("fulfill", "confirm_proforma")

    export_filename = 'invoices'
    export_fields = [
        ('Invoice #', 'invoice_number'),
        ('Date', 'issue_date'),
        ('Due Date', 'due_date'),
        ('Customer', lambda o: o.customer.name if o.customer else 'Walk-in'),
        ('Status', 'status'),
        ('Subtotal', 'subtotal'),
        ('Tax', 'tax_amount'),
        ('Total', 'total_amount'),
        ('Amount Due', 'amount_due'),
        ('Payment Method', 'payment_method'),
    ]
    """
    Sales invoice management.

    POST /sales/invoices/ — Create a new sale (triggers stock deduction)
    POST /sales/invoices/{id}/pay/ — Record a payment
    POST /sales/invoices/{id}/void/ — Void an invoice
    """

    serializer_class = InvoiceSerializer
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]
    # Writes: 60/min. Reads: the ordinary per-user hourly allowance — listing
    # both because throttle_classes REPLACES the defaults, so naming only the
    # write throttle left reads charged against the write budget.
    throttle_classes = [FinancialWriteThrottle, ExemptibleUserRateThrottle]
    filterset_class = InvoiceFilter
    search_fields = ["invoice_number", "customer__name"]
    # created_at breaks ties within a day: issue_date alone left same-day
    # invoices in arbitrary order under "Newest first".
    ordering_fields = ["issue_date", "created_at", "total_amount", "status"]

    def get_queryset(self):
        org = self._get_organisation()
        # Auto-mark overdue invoices on every list fetch
        try:
            from django.utils import timezone as tz
            today = tz.localdate()
            Invoice.objects.filter(
                organisation=org,
                due_date__lt=today,
                status__in=['confirmed', 'partially_paid', 'credit'],
            ).update(status=Invoice.Status.OVERDUE)
        except Exception:
            pass
        from django.db.models import Prefetch
        from .models import RefundRequest
        return Invoice.objects.filter(organisation=org).select_related("customer", "warehouse").prefetch_related(
            "items__product", "payments", "refund_payouts", "returns",
            Prefetch(
                "refund_requests",
                queryset=RefundRequest.objects.filter(
                    status=RefundRequest.Status.PENDING, expires_at__gt=timezone.now(),
                ).select_related("requested_by"),
                to_attr="open_refund_requests",
            ),
        )

    def create(self, request, *args, **kwargs):
        """Create a confirmed sale invoice.

        The Idempotency-Key and the sale commit together (apps/core/idempotency.py)."""
        return self.idempotent(request, 'invoice:create', lambda: self._create_inner(request))

    def _create_inner(self, request):

        # ── Plan limit check (atomic to prevent race-condition bypass) ────────
        # Guarded end-to-end: a bug or transient DB error in the limit check itself
        # must never block a legitimate sale with an opaque 500 ("unexpected error
        # occurred") — it should fail open (allow the write) and log, the same
        # best-effort posture used for GL posting elsewhere in this codebase.
        from django.db import transaction as _tx
        from django.utils import timezone as _tz
        from apps.subscriptions.services import SubscriptionService
        from apps.tenancy.models import Organisation
        try:
            org = self._get_organisation()
            _now = _tz.now()
            with _tx.atomic():
                Organisation.objects.select_for_update().get(pk=org.pk)
                monthly_count = Invoice.objects.filter(
                    organisation=org,
                    created_at__year=_now.year,
                    created_at__month=_now.month,
                ).count()
                _limit_err = SubscriptionService.get_write_limit_error(org, "max_invoices_per_month", monthly_count)
                if _limit_err:
                    return Response({"error": _limit_err, "upgrade_required": True}, status=402)
        except Exception:
            logger.exception("Invoice plan-limit check failed; allowing the write through")
        # ─────────────────────────────────────────────────────────────────────

        serializer = CreateSaleSerializer(data=request.data)
        if not serializer.is_valid():
            # Plain words, one sentence per problem
            messages = _plain_validation_errors(serializer.errors)
            return Response({"error": " | ".join(messages)}, status=400)

        d = serializer.validated_data

        try:
            warehouse = Warehouse.objects.get(
                id=d["warehouse_id"], organisation=request.organisation
            )
            customer = None
            if d.get("customer_id"):
                customer = Customer.objects.get(
                    id=d["customer_id"], organisation=request.organisation
                )
            location = None
            if d.get("location_id"):
                location = Location.objects.get(
                    id=d["location_id"], organisation=request.organisation
                )

            # Security: staff can only record themselves as sold_by.
            # Managers, admins, owners, and superusers may specify any name.
            raw_sold_by = d.get("sold_by", "").strip()
            can_override = request.user.is_superuser or has_minimum_role(
                request.user, request.organisation, "manager"
            )
            sold_by = raw_sold_by if (raw_sold_by and can_override) else ""

            invoice = SaleService.create_sale(
                organisation=request.organisation,
                created_by=request.user,
                customer=customer,
                warehouse=warehouse,
                items=d["items"],
                payment_method=d["payment_method"],
                notes=d.get("notes", ""),
                sold_by=sold_by,
                issue_date=d.get("issue_date"),
                due_date=d.get("due_date"),
                is_proforma=d.get("is_proforma", False),
                # A phone that sends no amount_paid pays in full (None); the web form always sends one.
                amount_paid=(d.get("amount_paid") if (getattr(request, "mobile_session", None) is None
                                                       or "amount_paid" in request.data) else None),
                amount_tendered=d.get("amount_tendered"),
                credit_applied=d.get("credit_applied"),
                location=location,
                wht_rate_id=d.get("wht_rate_id"),
                wht=_create_wht_spec(d),
                defer_fulfillment=d.get("defer_fulfillment", False),
                shipping_amount=d.get("shipping_amount"),
                delivery_charge=d.get("delivery_charge"),
                adjustment_amount=d.get("adjustment_amount"),
                # A walk-in sale (no customer) must always be paid in full: there is
                # nobody to chase for the rest. Only a manager or above may record one
                # as unpaid, and only by saying so (allow_unpaid_walk_in).
                strict_walk_in=not (d.get("allow_unpaid_walk_in") and can_override),
                put_balance_on_customer=True,
            )
            if getattr(request, "mobile_session", None) is not None:
                # Phone sale: ceilings and a mandatory "made on phone" audit line, inside this
                # transaction. A refusal (ValueError) rolls the whole sale back.
                from apps.mobile import money as _phone_money
                _phone_money.after_sale(request, request.organisation, invoice, _create_audit_changes(invoice))
            else:
                try:
                    from apps.core.models import AuditLog as _AL
                    _AL.log(
                        action=_AL.CREATE,
                        user=request.user,
                        organisation=request.organisation,
                        model_name='Invoice',
                        object_id=str(invoice.id),
                        object_repr=str(invoice),
                        changes=_create_audit_changes(invoice),
                        request=request,
                    )
                except Exception:
                    pass
            reply = InvoiceSerializer(invoice).data
            if getattr(request, "mobile_session", None) is not None:
                from apps.mobile import money as _phone_money
                reply = _phone_money.decorate_sale_reply(reply, invoice, request.organisation)
            return Response(reply, status=status.HTTP_201_CREATED)

        except (Warehouse.DoesNotExist, Customer.DoesNotExist) as e:
            return Response({"error": str(e)}, status=404)
        except Product.DoesNotExist as e:
            return Response({"error": f"Product not found: {e}"}, status=422)
        except (ValueError, DjangoValidationError, PermissionDenied) as e:
            # Period-locked (PermissionDenied), strict-GL / stock / store-credit
            # (ValueError) and validation errors all carry a clear, user-actionable
            # message — surface it instead of the opaque "unexpected error" toast
            # (this was the POS "An unexpected error occurred" bug on locked periods).
            msg = "; ".join(e.messages) if isinstance(e, DjangoValidationError) else str(e)
            return Response({"error": msg}, status=422)
        except IntegrityError as e:
            if "invoice_number" in str(e) or "unique" in str(e).lower():
                # Two sales saved at the same instant read the same next number. Nothing was kept
                # (this reply rolls the transaction back); the same request can simply be sent again.
                return Response(
                    {"error": "Another sale was saved at the same moment. Nothing was recorded. "
                              "Please try again.", "retry": True},
                    status=409,
                )
            return _error_response(e, "complete the sale")
        except Exception as e:
            return _error_response(e, "complete the sale")

    def _check_invoice_edit_permission(self, request):
        """
        Returns True if the user can edit invoices.
        Owner/admin always can. Other users need 'edit' level on the 'sales' module permission.
        """
        org = request.organisation
        if not org:
            return False
        if has_minimum_role(request.user, org, "admin"):
            return True
        # Check module-level 'edit' permission for sub-accounts
        from apps.tenancy.models import Membership, ModulePermission
        try:
            membership = Membership.objects.get(organisation=org, user=request.user, is_active=True)
            perm = ModulePermission.objects.filter(membership=membership, module="sales").first()
            return perm is not None and perm.access_level == "edit"
        except Membership.DoesNotExist:
            return False

    def update(self, request, *args, **kwargs):
        """
        PATCH /sales/invoices/{id}/ — Edit invoice metadata.

        Allowed fields: notes, due_date, issue_date, payment_method, folder, status (limited).
        Requires owner/admin role OR 'edit' sales module permission.
        Paid and voided invoices are read-only except for notes.
        """
        if not self._check_invoice_edit_permission(request):
            return Response(
                {"error": "You need edit-level sales permission to update invoices. Ask the account owner to grant access."},
                status=403,
            )

        invoice = self.get_object()
        from . import refunds as _refunds
        try:
            _refunds.assert_not_pending(invoice, "edited")
        except ValueError as e:
            return Response({"error": str(e)}, status=422)

        LOCKED_STATUSES = {Invoice.Status.PAID, Invoice.Status.VOIDED}
        if invoice.status in LOCKED_STATUSES:
            # Only allow notes update on paid/voided invoices
            allowed = {k: v for k, v in request.data.items() if k == "notes"}
            if not allowed:
                return Response(
                    {"error": f"Paid and voided invoices cannot be edited. Use Void + Re-issue for corrections."},
                    status=422,
                )
            request._full_data = allowed  # type: ignore[attr-defined]

        # Only allow safe metadata fields — never allow changing financial amounts
        ALLOWED_FIELDS = {"notes", "due_date", "issue_date", "payment_method", "folder", "status"}
        # Status can only be changed between non-financial states.
        # CONFIRMED belongs here as much as PAID: confirm_proforma() is the only
        # path that deducts stock via InventoryService.record_movement, so
        # setting it directly produced a confirmed sale with inventory never
        # reduced — the stock and sales ledgers silently disagreeing (M-1).
        if "status" in request.data:
            new_status = request.data.get("status")
            forbidden_transitions = {
                Invoice.Status.CONFIRMED,
                Invoice.Status.PAID,
                Invoice.Status.PARTIALLY_PAID,
                Invoice.Status.VOIDED,
            }
            if new_status in forbidden_transitions:
                return Response(
                    {"error": (
                        "This status is set by recording the actual event. Use the "
                        "Confirm, Pay or Void action so stock and the ledger are "
                        "updated with it."
                    )},
                    status=422,
                )
            # The rest are just as much the result of events: a confirmed sale set back to
            # "draft" could then be deleted with its stock and ledger entries left behind, and
            # "overdue", "credit" and "returned" are worked out from dates, terms and returns.
            # An edit may only switch an unconfirmed invoice between draft and proforma.
            unconfirmed = {Invoice.Status.DRAFT, Invoice.Status.PROFORMA}
            if new_status != invoice.status and not (
                    invoice.status in unconfirmed and new_status in unconfirmed):
                return Response(
                    {"error": (
                        "An invoice's status changes when something happens to it (confirm, pay, "
                        "return or void). Only a draft or proforma can be switched between the two."
                    )},
                    status=422,
                )

        # Filter data to only allowed fields
        filtered_data = {k: v for k, v in request.data.items() if k in ALLOWED_FIELDS}
        # An empty due date means "no due date". An empty issue date means "leave it as it is".
        if filtered_data.get("due_date") in ("", None):
            if "due_date" in filtered_data:
                filtered_data["due_date"] = None
        for blank_means_unchanged in ("issue_date", "payment_method"):
            if filtered_data.get(blank_means_unchanged) in ("", None):
                filtered_data.pop(blank_means_unchanged, None)
        serializer = self.get_serializer(invoice, data=filtered_data, partial=True)
        serializer.is_valid(raise_exception=True)
        from apps.core.mixins import _refuse_other_business_links
        _refuse_other_business_links(serializer.validated_data, invoice.organisation)  # the folder
        serializer.save()
        return Response(serializer.data)

    @action(detail=True, methods=["patch"], url_path="edit_lines")
    def edit_lines(self, request, pk=None):
        """
        PATCH /sales/invoices/{id}/edit_lines/

        Full invoice edit: line items, customer, dates, notes.
        Requires the same permission as update().
        Allowed on all statuses except paid and voided.

        Body:
          {
            "items": [{"product_id": ..., "quantity": ..., "unit_price": ..., "discount_percent": ...}],
            "customer_id": "...",      (optional)
            "warehouse_id": "...",     (optional)
            "notes": "...",            (optional)
            "issue_date": "YYYY-MM-DD",
            "due_date": "YYYY-MM-DD",
            "payment_method": "...",
            "shipping_amount": "..."   (optional; omit to leave unchanged)
          }
        """
        if not self._check_invoice_edit_permission(request):
            return Response(
                {"error": "You need edit-level sales permission to update invoices."},
                status=403,
            )

        invoice = self.get_object()

        items = request.data.get("items")
        if not items or not isinstance(items, list) or len(items) == 0:
            return Response({"error": "At least one line item is required."}, status=422)
        # the same bounds as a new sale: quantity > 0, discount 0-100, tax rate >= 0, <= 200 lines
        item_ser = CreateSaleSerializer.ItemInputSerializer(data=items, many=True, min_length=1, max_length=200)
        if not item_ser.is_valid():
            flat = _plain_validation_errors(item_ser.errors, "items")
            return Response({"error": " | ".join(flat) or "Invalid line items."}, status=422)
        items = item_ser.validated_data

        # Resolve optional foreign keys
        customer = None
        customer_id = request.data.get("customer_id")
        if customer_id:
            from apps.customers.models import Customer
            try:
                customer = Customer.objects.get(id=customer_id, organisation=request.organisation)
            except Customer.DoesNotExist:
                return Response({"error": "Customer not found."}, status=404)

        warehouse = None
        warehouse_id = request.data.get("warehouse_id")
        if warehouse_id:
            from apps.inventory.models import Warehouse
            try:
                warehouse = Warehouse.objects.get(id=warehouse_id, organisation=request.organisation)
            except Warehouse.DoesNotExist:
                return Response({"error": "Warehouse not found."}, status=404)

        from datetime import date as _date, datetime as _dt
        def parse_date(s):
            if not s:
                return None
            try:
                return _dt.strptime(s, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                return None

        try:
            updated = SaleService.update_sale(
                invoice=invoice,
                updated_by=request.user,
                customer=customer,
                warehouse=warehouse,
                items=items,
                notes=request.data.get("notes", invoice.notes),
                issue_date=parse_date(request.data.get("issue_date")),
                due_date=parse_date(request.data.get("due_date")),
                payment_method=request.data.get("payment_method"),
                shipping_amount=request.data.get("shipping_amount"),
                delivery_charge=request.data.get("delivery_charge"),
            )
        except Exception as exc:
            return _error_response(exc, "update this invoice")

        serializer = self.get_serializer(updated)
        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        """
        DELETE /sales/invoices/{id}/ — Soft-delete an invoice.

        Requires owner/admin role. Only draft and proforma invoices may be deleted —
        confirmed/paid invoices must be voided to preserve the audit trail.
        """
        org = request.organisation
        if not org or not has_minimum_role(request.user, org, "admin"):
            return Response(
                {"error": "Only the account owner or admin can delete invoices."},
                status=403,
            )

        invoice = self.get_object()
        DELETABLE_STATUSES = {Invoice.Status.DRAFT, Invoice.Status.PROFORMA}
        if invoice.status not in DELETABLE_STATUSES:
            return Response(
                {"error": f"Only draft and proforma invoices can be deleted. To cancel a confirmed invoice, use the Void action instead."},
                status=422,
            )

        invoice.delete()  # SoftDeleteModel.delete() sets is_deleted=True
        logger.info("Invoice %s deleted by %s", invoice.invoice_number, request.user.email)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/pay/ — Record a payment."""
        return self.idempotent(request, f'invoice:pay:{pk}', lambda: self._pay_inner(request, pk))

    def _pay_inner(self, request, pk):
        invoice = self.get_object()
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data

        try:
            payment = SaleService.record_payment(
                invoice=invoice,
                amount=d["amount"],
                method=d["method"],
                reference=d.get("reference", ""),
                received_by=request.user,
                wht=serializer.wht_spec(),
                cheque_number=d.get("cheque_number", ""),
            )
            data = dict(SalePaymentSerializer(payment).data)
            if getattr(payment, "wht_warning", ""):
                data["wht_warning"] = payment.wht_warning
            if getattr(request, "mobile_session", None) is not None:
                from apps.mobile import money as _phone_money
                _phone_money.after_payment(request, request.organisation, payment, {
                    "invoice": str(invoice.id), "amount": str(payment.amount), "method": payment.method})
                invoice.refresh_from_db()
                data["invoice_amount_paid"] = str(invoice.amount_paid)
                data["invoice_amount_due"] = str(invoice.amount_due)
                data["invoice_status"] = str(invoice.status)
            return Response(data, status=201)
        except Exception as e:
            return _error_response(e, "record this payment")

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def pay_split(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/pay_split/ — record multiple tenders
        (split payment: e.g. part cash + part transfer) in one call."""
        return self.idempotent(request, f'invoice:pay_split:{pk}', lambda: self._pay_split_inner(request, pk))

    def _pay_split_inner(self, request, pk):
        invoice = self.get_object()
        tenders = request.data.get("tenders") or request.data.get("payments") or []
        try:
            payments = SaleService.record_split_payment(invoice, tenders, received_by=request.user)
        except Exception as e:
            return _error_response(e, "record these payments")
        invoice.refresh_from_db()
        return Response({
            "payments": SalePaymentSerializer(payments, many=True).data,
            "invoice": InvoiceSerializer(invoice).data,
        }, status=201)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def void(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/void/   {reason_code, reason_note}

        Destructive (reverses the GL entry), so it needs 'edit' level on the
        sales tick, not just 'write' (POST alone counts as create).

        A reason is required. If money was taken on the invoice a second person
        (manager / admin) must approve: the answer is then 202 with outcome
        "requested" and nothing is posted yet. The owner approves their own void
        at once (recorded as self-approved). 200 with outcome "voided" otherwise.
        """
        if not (
            request.user.is_superuser or self._check_invoice_edit_permission(request)
        ):
            return Response(
                {"error": "Voiding an invoice needs full edit access to Sales. "
                          "Ask an owner or admin."},
                status=403,
            )
        return self.idempotent(request, f'invoice:void:{pk}', lambda: self._void_inner(request, pk))

    def _void_inner(self, request, pk):
        from . import refunds
        from .serializers import RefundRequestSerializer
        invoice = self.get_object()
        try:
            result = refunds.submit_void(
                invoice, request.user, request.data.get("reason_code"), request.data.get("reason_note"),
                request=request,
            )
        except refunds.RefundError as e:
            return Response({"error": str(e)}, status=e.status)
        except PermissionDenied as e:
            return Response({"error": str(e) or "You are not allowed to do this."}, status=403)
        except Exception as e:
            return _error_response(e, "void this invoice")
        data = dict(InvoiceSerializer(self.get_queryset().get(pk=invoice.pk)).data)
        data["outcome"] = result["outcome"]
        if result["request"] is not None:
            data["refund_request"] = RefundRequestSerializer(result["request"]).data
        return Response(data, status=202 if result["outcome"] == "requested" else 200)

    @action(detail=True, methods=["get"], url_path="void_preview",
            permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales])
    def void_preview(self, request, pk=None):
        """GET .../void_preview/ — what a void would do, in numbers, for the confirmation."""
        from . import refunds
        data = refunds.describe_void(self.get_object())
        data["can_self_approve"] = refunds.may_self_approve(request.user, request.organisation)
        return Response(data)

    @action(detail=True, methods=["get"], url_path="refund_info",
            permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales])
    def refund_info(self, request, pk=None):
        """GET .../refund_info/ — how much can be given back without a void, and by which method."""
        from . import refunds
        invoice = self.get_object()
        held = {k: refunds.money_str(v) for k, v in refunds.held_by_method(invoice).items() if v > 0}
        return Response({
            "cap": refunds.money_str(refunds.deposit_refund_cap(invoice)),
            "money_received": refunds.money_str(refunds.money_received(invoice)),
            "value_delivered": refunds.money_str(refunds.value_delivered(invoice)),
            "held_by_method": held,
            "reasons": [{"code": c, "label": l} for c, l in refunds.VOID_REASONS],
        })

    @action(detail=True, methods=["post"], url_path="refund_deposit",
            permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales])
    def refund_deposit(self, request, pk=None):
        """POST .../refund_deposit/ {amount, method, reason_code, reason_note}

        Give back part of the money paid on an invoice (not a void). Always needs a
        second person's approval; the owner approves their own at once."""
        if not (request.user.is_superuser or self._check_invoice_edit_permission(request)):
            return Response({"error": "Giving money back needs full edit access to Sales. Ask an owner or admin."}, status=403)
        return self.idempotent(request, f'invoice:refund_deposit:{pk}', lambda: self._refund_deposit_inner(request, pk))

    def _refund_deposit_inner(self, request, pk):
        from . import refunds
        from .serializers import RefundRequestSerializer
        invoice = self.get_object()
        try:
            result = refunds.submit_deposit_refund(
                invoice, request.user, request.data.get("amount"), request.data.get("method"),
                request.data.get("reason_code"), request.data.get("reason_note"), request=request,
            )
        except refunds.RefundError as e:
            return Response({"error": str(e)}, status=e.status)
        except PermissionDenied as e:
            return Response({"error": str(e) or "You are not allowed to do this."}, status=403)
        except Exception as e:
            return _error_response(e, "refund this money")
        data = dict(InvoiceSerializer(self.get_queryset().get(pk=invoice.pk)).data)
        data["outcome"] = result["outcome"]
        data["refund_request"] = RefundRequestSerializer(result["request"]).data
        return Response(data, status=202 if result["outcome"] == "requested" else 200)

    @action(detail=True, methods=["get"], url_path="refund_audit",
            permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales])
    def refund_audit(self, request, pk=None):
        """GET .../refund_audit/ — the append-only record of every void / refund step on this invoice."""
        from .models import RefundAuditEntry
        from .serializers import RefundAuditEntrySerializer
        invoice = self.get_object()
        rows = RefundAuditEntry.objects.filter(organisation=request.organisation, invoice=invoice)
        return Response(RefundAuditEntrySerializer(rows, many=True).data)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def process_return(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/process_return/ — Create a sales return."""
        return self.idempotent(request, f'invoice:return:{pk}', lambda: self._process_return_inner(request, pk))

    def _process_return_inner(self, request, pk):
        from . import refunds
        invoice = self.get_object()
        serializer = ProcessReturnSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        try:
            from django.db import transaction as _tx
            with _tx.atomic():
                sale_return = SaleService.process_return(
                    organisation=request.organisation,
                    invoice=invoice,
                    items=d["items"],
                    reason=d["reason"],
                    notes=d.get("notes", ""),
                    processed_by=request.user,
                    restocked=d.get("restocked", True),
                    return_date=d.get("return_date"),
                    refund_method=d.get("refund_method"),
                    refund_delivery=d.get("refund_delivery", False),
                )
            return Response(SaleReturnSerializer(sale_return).data, status=201)
        except refunds.RefundError as e:
            return Response({"error": str(e)}, status=e.status)
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            logger.exception("Unexpected error processing return")
            return _error_response(e, "process this return")

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def confirm_proforma(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/confirm_proforma/ — convert proforma to confirmed invoice.

        Posts exactly what a new sale would (stock out unless fulfilment is
        deferred, the sale journal, the customer's debt) in one transaction."""
        try:
            can_override = request.user.is_superuser or has_minimum_role(
                request.user, request.organisation, "manager")
            invoice = SaleService.confirm_proforma(
                self.get_object(), actor=request.user,
                allow_unpaid_walk_in=bool(request.data.get("allow_unpaid_walk_in")) and can_override,
            )
            return Response(InvoiceSerializer(invoice).data)
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            logger.exception("Error confirming proforma")
            return _error_response(e, "confirm this proforma")

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def fulfill(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/fulfill/ — deduct stock + post GL for a deferred invoice."""
        invoice = self.get_object()
        try:
            invoice = SaleService.fulfill_invoice(invoice, actor=request.user)
            return Response(InvoiceSerializer(invoice).data)
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            logger.exception("Error fulfilling invoice")
            return _error_response(e, "fulfil this invoice")

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsOwnerOrAdmin])
    def delete_invoice(self, request, pk=None):
        """
        POST /api/v1/sales/invoices/{id}/delete_invoice/ — Reversal-based hard delete.

        Unlike DELETE (which only soft-deletes draft/proforma invoices), this
        action can delete ANY invoice: it reverses GL postings, restores stock,
        and resets customer balance contributions before soft-deleting the
        invoice and its line items/payments. Owner/admin or superuser only.
        """
        invoice = self.get_object()
        try:
            SaleService.delete_invoice(invoice, actor=request.user)
            return Response(status=204)
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            logger.exception("Error deleting invoice")
            return _error_response(e, "delete this invoice")

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def send_email(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/send_email/ — send invoice to customer by email."""
        import re as _re
        from django.core.validators import validate_email
        invoice = self.get_object()
        requested_email = request.data.get("to_email", "")
        if not isinstance(requested_email, str):
            return Response({"error": "Enter a single valid email address."}, status=422)
        requested_email = requested_email.strip()
        if requested_email:
            try:
                if _re.search(r"[\s,;<>]", requested_email):
                    raise DjangoValidationError("bad")
                validate_email(requested_email)
            except DjangoValidationError:
                return Response({"error": "Enter a single valid email address."}, status=422)

        # Only owners/admins may send to an address other than the customer's own --
        # including a walk-in invoice, which has no customer address at all.
        customer_email = (invoice.customer.email if invoice.customer else "") or ""
        if requested_email and requested_email.lower() != customer_email.lower():
            from apps.core.permissions import has_minimum_role
            if not has_minimum_role(request.user, request.organisation, "admin"):
                return Response(
                    {"error": "Only admins can redirect an invoice to a different email address."},
                    status=403,
                )

        to_email = requested_email or customer_email
        if not to_email:
            return Response({"error": "No recipient email address provided"}, status=422)

        # The attachment: a real PDF, at most 5 MB once decoded.
        validated_pdf_b64 = None
        raw_pdf = request.data.get("pdf_base64")
        if raw_pdf:
            import base64 as _b64
            try:
                if not isinstance(raw_pdf, str) or len(raw_pdf) > 7_200_000:
                    raise ValueError("too large")
                pdf_raw = _b64.b64decode(raw_pdf, validate=True)
                if len(pdf_raw) > 5 * 1024 * 1024 or not pdf_raw.startswith(b"%PDF-"):
                    raise ValueError("not a pdf")
            except Exception:
                return Response({"error": "The attachment must be a PDF of at most 5 MB."}, status=422)
            validated_pdf_b64 = raw_pdf

        # Get org SMTP config
        try:
            email_cfg = request.organisation.email_config
            if not email_cfg.is_active:
                return Response({"error": "Email is not configured. Go to Settings → Email."}, status=422)
        except Exception:
            return Response({"error": "Email is not configured. Go to Settings → Email."}, status=422)

        if not _within_daily_email_cap(request.organisation):
            return Response(
                {"error": "The daily limit of invoice emails for this business has been reached. Try again tomorrow."},
                status=429,
            )

        try:
            import smtplib
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText
            from django.utils.html import escape as _esc

            def _one_line(v):
                return _re.sub(r"[\r\n]+", " ", str(v or "")).strip()

            from_name  = _one_line(email_cfg.from_name or request.organisation.name)
            from_email = _one_line(email_cfg.from_email or email_cfg.smtp_username)

            items_html = "".join(
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee'>{_esc(i.product.name)}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_esc(str(i.quantity))}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_esc(str(i.unit_price))}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right;font-weight:bold'>{_esc(str(i.line_total))}</td></tr>"
                for i in invoice.items.all()
            )
            customer_name = _esc(invoice.customer.name) if invoice.customer else 'Customer'
            summary_html = "".join(
                f"<p style='margin:4px 0'>{_esc(label)}: <strong>{amount:,.2f}</strong></p>"
                for label, amount in _email_summary_rows(invoice)
            )
            # After a return: Total, Returns, Paid and Balance Due must add up
            from . import balances as _balances
            returns_amt = _balances.returns_credit(invoice)
            returns_html = (
                f"<p style='margin:4px 0'>Returns: <strong>-{returns_amt:,.2f}</strong></p>"
                if returns_amt > 0 else ""
            )
            html = f"""
<html><body style='font-family:Arial,sans-serif;color:#333;max-width:600px;margin:auto'>
  <div style='background:#f97316;padding:20px;text-align:center'>
    <h1 style='color:white;margin:0;font-size:24px'>INVOICE</h1>
    <p style='color:white;margin:5px 0 0'>#{_esc(invoice.invoice_number)}</p>
  </div>
  <div style='padding:24px'>
    <p>Dear {customer_name},</p>
    <p>Please find your invoice details below.</p>
    <table style='width:100%;border-collapse:collapse;margin:16px 0'>
      <thead><tr style='background:#f97316;color:white'>
        <th style='padding:8px 10px;text-align:left'>Item</th>
        <th style='padding:8px 10px;text-align:right'>Qty</th>
        <th style='padding:8px 10px;text-align:right'>Unit Price</th>
        <th style='padding:8px 10px;text-align:right'>Total</th>
      </tr></thead>
      <tbody>{items_html}</tbody>
    </table>
    <div style='text-align:right;margin-top:12px'>
      {summary_html}
      {returns_html}
      <p style='margin:4px 0'>Paid: <strong style='color:green'>{_esc(str(invoice.amount_paid))}</strong></p>
      <p style='margin:4px 0;font-size:18px'>Balance Due: <strong style='color:{"red" if float(invoice.amount_due) > 0 else "green"}'>{_esc(str(invoice.amount_due))}</strong></p>
    </div>
    <hr style='margin:24px 0'>
    <p style='color:#888;font-size:12px'>Issued by {_esc(from_name)}. Thank you for your business.</p>
  </div>
</body></html>"""

            msg = MIMEMultipart("mixed")
            msg["Subject"] = f"Invoice {invoice.invoice_number} from {from_name}"
            msg["From"]    = f"{from_name} <{from_email}>"
            msg["To"]      = to_email

            # HTML body wrapped in alternative part
            alt = MIMEMultipart("alternative")
            alt.attach(MIMEText(html, "html"))
            msg.attach(alt)

            # Attach PDF if provided
            pdf_base64 = validated_pdf_b64
            if pdf_base64:
                import base64
                from email.mime.base import MIMEBase
                from email import encoders
                try:
                    pdf_bytes = base64.b64decode(pdf_base64)
                    pdf_part = MIMEBase("application", "pdf")
                    pdf_part.set_payload(pdf_bytes)
                    encoders.encode_base64(pdf_part)
                    pdf_part.add_header(
                        "Content-Disposition",
                        "attachment",
                        filename=f"Invoice-{invoice.invoice_number}.pdf",
                    )
                    msg.attach(pdf_part)

                    # Auto-save to Google Drive if connected — this is the
                    # only point the backend ever sees actual invoice PDF
                    # bytes server-side (invoice PDFs are otherwise rendered
                    # client-side; see apps.reports.exporters' docstring
                    # note on the client-side pdfUtils template). Never
                    # raises — a Drive hiccup must not stop the email send.
                    from apps.connectors.services import maybe_save_pdf_to_drive
                    maybe_save_pdf_to_drive(
                        request.organisation, f"Invoice-{invoice.invoice_number}.pdf", pdf_bytes,
                    )
                except Exception:
                    pass  # skip attachment on decode error — still send the email

            import ssl as _ssl
            ctx = _ssl.create_default_context()
            # Some SMTP servers use certificates that fail strict Python SSL
            # validation (e.g. missing Basic Constraints critical flag).
            # Disable hostname/cert checking for outbound SMTP — acceptable risk.
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
            if email_cfg.use_tls:
                # STARTTLS mode (typically port 587)
                conn = smtplib.SMTP(email_cfg.smtp_host, email_cfg.smtp_port, timeout=20)
                conn.ehlo()
                conn.starttls(context=ctx)
                conn.ehlo()
            else:
                # Direct SSL mode (typically port 465)
                conn = smtplib.SMTP_SSL(email_cfg.smtp_host, email_cfg.smtp_port, timeout=20, context=ctx)
                conn.ehlo()
            conn.login(email_cfg.smtp_username, email_cfg.smtp_password)
            conn.sendmail(from_email, [to_email], msg.as_string())
            try:
                conn.quit()
            except Exception:
                pass  # ignore quit errors — message is already sent

            return Response({"message": f"Invoice sent to {to_email}"})
        except smtplib.SMTPAuthenticationError:
            return Response({"error": "SMTP authentication failed. Check your username and password in Settings → Email."}, status=422)
        except smtplib.SMTPConnectError as e:
            return Response({"error": "Could not connect to the email server. Check the host and port in Settings → Email."}, status=422)
        except OSError as e:
            err_str = str(e)
            if '10054' in err_str or 'forcibly closed' in err_str.lower():
                return Response({"error": "SMTP connection was reset by the server. Try switching between STARTTLS (port 587) and SSL (port 465) in Settings → Email."}, status=422)
            logger.warning("Invoice email network error: %s", err_str)
            return Response({"error": "Network error while sending the email. Try again, or check the email settings."}, status=422)
        except Exception:
            logger.exception("Email send failed")
            return Response({"error": "Failed to send email. Please check your SMTP settings."}, status=422)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated, IsStaff, _ModAccess_sales],
    )
    def extend_due_date(self, request, pk=None):
        """POST /api/v1/sales/invoices/{id}/extend_due_date/
        Body: { new_due_date: "YYYY-MM-DD", reason: "optional note" }
        """
        from datetime import date
        invoice = self.get_object()
        new_due_date = request.data.get("new_due_date")
        reason = request.data.get("reason", "")
        if not new_due_date:
            return Response({"error": "new_due_date is required"}, status=422)
        try:
            parsed = date.fromisoformat(new_due_date)
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=422)
        if parsed <= timezone.localdate():
            return Response({"error": "New due date must be in the future."}, status=422)

        old_date = invoice.due_date
        invoice.due_date = parsed
        # If the invoice was overdue, reset status back to credit so it's collectable again
        if invoice.status == "overdue":
            invoice.status = "credit"
        invoice.save(update_fields=["due_date", "status"])

        try:
            from apps.core.utils import log_audit
            log_audit(request, invoice, "UPDATE",
                      f"Due date extended from {old_date} to {parsed}. Reason: {reason}")
        except Exception:
            pass

        return Response(InvoiceSerializer(invoice, context={"request": request}).data)

    @action(detail=False, methods=["get"])
    def owner_analytics(self, request):
        """GET /sales/invoices/owner_analytics/?period=month
        Owner-only view: total revenue vs company COGS vs owner COGS vs gross profit at each level.
        period: today | week | month | year | all
        """
        from django.db.models import Sum, DecimalField
        from django.db.models.functions import Coalesce
        import decimal

        org = self._get_organisation()

        # Verify owner or admin
        from apps.tenancy.models import Membership
        try:
            membership = Membership.objects.get(
                organisation=org, user=request.user, is_active=True
            )
        except Membership.DoesNotExist:
            return Response({"error": "Not a member"}, status=403)
        if membership.role not in (Membership.Role.OWNER, Membership.Role.ADMIN):
            return Response({"error": "Owner or admin access required"}, status=403)

        period = request.query_params.get("period", "month")
        today = timezone.localdate()
        if period == "today":
            date_from = today
        elif period == "week":
            date_from = today - datetime.timedelta(days=7)
        elif period == "year":
            date_from = today - datetime.timedelta(days=365)
        elif period == "all":
            date_from = None
        else:
            date_from = today - datetime.timedelta(days=30)

        active_statuses = [
            Invoice.Status.CONFIRMED, Invoice.Status.PAID,
            Invoice.Status.PARTIALLY_PAID, Invoice.Status.OVERDUE,
            Invoice.Status.CREDIT,
        ]
        item_qs = SaleItem.objects.filter(
            invoice__organisation=org, invoice__status__in=active_statuses
        ).select_related("product")
        if date_from:
            item_qs = item_qs.filter(invoice__issue_date__gte=date_from)

        zero = decimal.Decimal("0")
        total_revenue = zero
        company_cogs = zero
        owner_cogs = zero
        product_map: dict = {}

        # Single pass over item_qs (was iterated twice) — halves DB/CPU cost
        # for orgs with large sales volumes while keeping identical arithmetic.
        for item in item_qs:
            qty = item.quantity
            owner_price = item.product.owner_cost_price or zero
            item_owner_cogs = qty * owner_price

            total_revenue += item.line_total
            company_cogs += item.cost_of_goods
            owner_cogs += item_owner_cogs

            pid = str(item.product_id)
            if pid not in product_map:
                product_map[pid] = {
                    "product_name": item.product.name,
                    "revenue": zero,
                    "company_cogs": zero,
                    "owner_cogs": zero,
                }
            product_map[pid]["revenue"] += item.line_total
            product_map[pid]["company_cogs"] += item.cost_of_goods
            product_map[pid]["owner_cogs"] += item_owner_cogs

        company_gross = total_revenue - company_cogs
        owner_gross = total_revenue - owner_cogs
        company_margin = (company_gross / total_revenue * 100) if total_revenue else zero
        owner_margin = (owner_gross / total_revenue * 100) if total_revenue else zero

        # Top products by owner profit

        top_products = sorted(
            [
                {
                    "product_name": v["product_name"],
                    "revenue": str(v["revenue"].quantize(decimal.Decimal("0.01"))),
                    "company_gross": str((v["revenue"] - v["company_cogs"]).quantize(decimal.Decimal("0.01"))),
                    "owner_gross": str((v["revenue"] - v["owner_cogs"]).quantize(decimal.Decimal("0.01"))),
                }
                for v in product_map.values()
            ],
            key=lambda x: float(x["owner_gross"]),
            reverse=True,
        )[:10]

        return Response({
            "period": period,
            "total_revenue": str(total_revenue.quantize(decimal.Decimal("0.01"))),
            "company_cogs": str(company_cogs.quantize(decimal.Decimal("0.01"))),
            "owner_cogs": str(owner_cogs.quantize(decimal.Decimal("0.01"))),
            "company_gross_profit": str(company_gross.quantize(decimal.Decimal("0.01"))),
            "owner_gross_profit": str(owner_gross.quantize(decimal.Decimal("0.01"))),
            "company_margin_pct": str(company_margin.quantize(decimal.Decimal("0.1"))),
            "owner_margin_pct": str(owner_margin.quantize(decimal.Decimal("0.1"))),
            "top_products": top_products,
        })

    @action(detail=False, methods=["get"])
    def warehouse_sales(self, request):
        """GET /sales/invoices/warehouse_sales/?period=month
        Returns revenue totals grouped by warehouse, with top-5 products per warehouse.
        period: today | week | month | year | all (default: month)
        """
        from django.db.models import Sum, Count, DecimalField
        from django.db.models.functions import Coalesce
        import decimal

        org = self._get_organisation()
        period = request.query_params.get("period", "month")

        today = timezone.localdate()
        if period == "today":
            date_from = today
        elif period == "week":
            date_from = today - datetime.timedelta(days=7)
        elif period == "year":
            date_from = today - datetime.timedelta(days=365)
        elif period == "all":
            date_from = None
        else:  # month
            date_from = today - datetime.timedelta(days=30)

        active_statuses = [
            Invoice.Status.CONFIRMED, Invoice.Status.PAID,
            Invoice.Status.PARTIALLY_PAID, Invoice.Status.OVERDUE,
            Invoice.Status.CREDIT,
        ]
        qs = Invoice.objects.filter(organisation=org, status__in=active_statuses)
        if date_from:
            qs = qs.filter(issue_date__gte=date_from)

        # Revenue per warehouse
        warehouse_totals = (
            qs.values("warehouse__id", "warehouse__name")
            .annotate(
                total_revenue=Coalesce(Sum("total_amount"), decimal.Decimal("0"), output_field=DecimalField()),
                invoice_count=Count("id"),
            )
            .order_by("-total_revenue")
        )

        results = []
        for row in warehouse_totals:
            wid = row["warehouse__id"]
            # Top 5 products for this warehouse in this period
            item_qs = SaleItem.objects.filter(
                invoice__organisation=org,
                invoice__status__in=active_statuses,
                invoice__warehouse_id=wid,
            )
            if date_from:
                item_qs = item_qs.filter(invoice__issue_date__gte=date_from)
            top_products = (
                item_qs
                .values("product__name")
                .annotate(
                    units=Coalesce(Sum("quantity"), decimal.Decimal("0"), output_field=DecimalField()),
                    revenue=Coalesce(Sum("line_total"), decimal.Decimal("0"), output_field=DecimalField()),
                )
                .order_by("-revenue")[:5]
            )
            results.append({
                "warehouse_id": str(wid),
                "warehouse_name": row["warehouse__name"],
                "total_revenue": str(row["total_revenue"]),
                "invoice_count": row["invoice_count"],
                "top_products": [
                    {
                        "product_name": p["product__name"],
                        "units_sold": str(p["units"]),
                        "revenue": str(p["revenue"]),
                    }
                    for p in top_products
                ],
            })

        return Response({"period": period, "results": results})

    @action(detail=False, methods=["get"])
    def product_history(self, request):
        """GET /api/v1/sales/invoices/product_history/?product_id=<uuid>
        Returns all sale line items for a specific product (most recent first),
        with a synthetic "Opening Balance" row prepended per warehouse that has
        take-on stock — otherwise this view (and the "Sales History" modal it
        backs) never shows where a product's stock count actually started.
        """
        org = self._get_organisation()
        product_id = request.query_params.get("product_id")
        if not product_id:
            return Response({"error": "product_id is required"}, status=400)
        try:
            product = Product.objects.get(id=product_id, organisation=org)
        except Product.DoesNotExist:
            return Response({"error": "Product not found"}, status=404)

        qs = SaleItem.objects.filter(invoice__organisation=org, product=product)
        date_from = request.query_params.get("date_from")
        date_to = request.query_params.get("date_to")
        if date_from:
            qs = qs.filter(invoice__issue_date__gte=date_from)
        if date_to:
            qs = qs.filter(invoice__issue_date__lte=date_to)
        items = (
            qs.select_related(
                "invoice",
                "invoice__customer",
                "invoice__warehouse",
                "invoice__created_by",
            )
            .order_by("-invoice__issue_date")[:500]
        )

        results = []
        for item in items:
            inv = item.invoice
            created_by = inv.created_by
            sold_by = (
                f"{created_by.first_name} {created_by.last_name}".strip()
                or created_by.email
            )
            results.append(
                {
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "issue_date": inv.issue_date.isoformat(),
                    "customer_name": inv.customer.name if inv.customer else "Walk-in",
                    "sold_by": sold_by,
                    "warehouse": inv.warehouse.name,
                    "payment_method": inv.payment_method,
                    "quantity": str(item.quantity),
                    "unit_price": str(item.unit_price),
                    "line_total": str(item.line_total),
                    "status": inv.status,
                }
            )

        # Opening balance — one row per warehouse with take-on stock, shaped like
        # a SaleItem row so it slots into the same table/export without a
        # frontend contract change. StockMovement has no date field of its own
        # for a backdated take-on (created_at would show "today" rather than the
        # date the user specified), so the real date is resolved from the linked
        # opening-balance JournalEntry's entry_date instead.
        import decimal
        from apps.inventory.models import StockMovement
        from apps.accounting.models import JournalEntry

        opening_moves = list(
            StockMovement.objects.filter(
                organisation=org, product=product, movement_type="opening",
            ).select_related("warehouse").order_by("warehouse_id", "-created_at")
        )
        qty_by_wh = {}
        latest_by_wh = {}
        for m in opening_moves:
            qty_by_wh[m.warehouse_id] = qty_by_wh.get(m.warehouse_id, decimal.Decimal("0")) + m.quantity
            latest_by_wh.setdefault(m.warehouse_id, m)  # first seen per warehouse = most recent (order_by -created_at)

        date_from_d = datetime.date.fromisoformat(date_from) if date_from else None
        date_to_d = datetime.date.fromisoformat(date_to) if date_to else None

        opening_rows = []
        for wh_id, qty in qty_by_wh.items():
            if qty == 0:
                continue
            latest = latest_by_wh[wh_id]
            je = JournalEntry.objects.filter(
                organisation=org, source_type="opening_balance",
                source_ref__startswith=latest.reference,
            ).order_by("-created_at").first()
            take_on_date = je.entry_date if je else latest.created_at.date()
            if date_from_d and take_on_date < date_from_d:
                continue
            if date_to_d and take_on_date > date_to_d:
                continue
            opening_rows.append({
                "invoice_id": f"opening-{wh_id}",
                "invoice_number": "Opening Balance",
                "issue_date": take_on_date.isoformat(),
                "customer_name": "—",
                "sold_by": "—",
                "warehouse": latest.warehouse.name,
                "payment_method": "",
                "quantity": str(qty),
                "unit_price": str(latest.unit_cost),
                "line_total": str(qty * latest.unit_cost),
                "status": "opening",
            })

        return Response({"product_name": product.name, "results": opening_rows + results})


class InvoiceFolderViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """CRUD for invoice folders. GET /sales/folders/, POST, PATCH, DELETE."""
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]

    def get_serializer_class(self):
        from .serializers import InvoiceFolderSerializer
        return InvoiceFolderSerializer

    def get_queryset(self):
        from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
        from django.db.models.functions import Coalesce

        org = self._get_organisation()
        qs = InvoiceFolder.objects.filter(organisation=org)
        parent = self.request.query_params.get('parent')
        if parent == 'null':
            qs = qs.filter(parent__isnull=True)
        elif parent:
            qs = qs.filter(parent_id=parent)
        # Per-row counts as subqueries — avoids 2 queries per folder (N+1).
        children_sq = (InvoiceFolder.objects.filter(parent=OuterRef('pk'))
                       .values('parent').annotate(c=Count('id')).values('c')[:1])
        invoices_sq = (Invoice.objects.filter(folder=OuterRef('pk'))
                       .values('folder').annotate(c=Count('id')).values('c')[:1])
        return qs.annotate(
            _children_count=Coalesce(Subquery(children_sq, output_field=IntegerField()), Value(0, output_field=IntegerField())),
            _invoices_count=Coalesce(Subquery(invoices_sq, output_field=IntegerField()), Value(0, output_field=IntegerField())),
        )

    def perform_create(self, serializer):
        serializer.save(organisation=self._get_organisation())

    @action(detail=True, methods=['get'])
    def contents(self, request, pk=None):
        """GET /sales/folders/{id}/contents/ — folder + children + invoices inside."""
        from .serializers import InvoiceFolderSerializer
        org = self._get_organisation()
        try:
            folder = InvoiceFolder.objects.get(id=pk, organisation=org)
        except InvoiceFolder.DoesNotExist:
            return Response({'error': 'Folder not found'}, status=404)
        children = InvoiceFolder.objects.filter(parent=folder, organisation=org)
        invoices = Invoice.objects.filter(folder=folder, organisation=org).select_related(
            'customer', 'warehouse'
        ).prefetch_related('items__product', 'payments', 'refund_payouts')
        from .serializers import InvoiceSerializer
        return Response({
            'folder': InvoiceFolderSerializer(folder).data,
            'children': InvoiceFolderSerializer(children, many=True).data,
            'invoices': InvoiceSerializer(invoices, many=True).data,
        })


class SaleReturnViewSet(TenantFilterMixin, viewsets.ReadOnlyModelViewSet):
    """List and retrieve sale returns (credit notes)."""

    serializer_class = SaleReturnSerializer
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]
    search_fields = ["return_number", "invoice__invoice_number", "invoice__customer__name"]

    def get_queryset(self):
        org = self._get_organisation()
        qs = SaleReturn.objects.filter(organisation=org).select_related(
            "invoice", "invoice__customer", "processed_by"
        ).prefetch_related("items__product")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")
        if date_from:
            qs = qs.filter(return_date__gte=date_from)
        if date_to:
            qs = qs.filter(return_date__lte=date_to)
        return qs


class RecurringInvoiceViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """Manage recurring invoice templates."""

    idempotent_actions = ("create", "generate_now")

    serializer_class = RecurringInvoiceSerializer
    permission_classes = [IsAuthenticated, IsStaff, _PlanRecurring, _ModAccess_recurring]

    def get_queryset(self):
        org = self._get_organisation()
        return RecurringInvoice.objects.filter(organisation=org).select_related('customer', 'warehouse')

    def perform_create(self, serializer):
        org = self._get_organisation()
        serializer.save(organisation=org, created_by=self.request.user)

    @action(detail=True, methods=['post'])
    def generate_now(self, request, pk=None):
        """Immediately generate an invoice from this recurring template."""
        ri = self.get_object()
        org = self._get_organisation()
        try:
            from apps.inventory.models import Warehouse
            from apps.customers.models import Customer
            from decimal import Decimal

            warehouse = ri.warehouse
            customer = ri.customer
            items_raw = ri.items if isinstance(ri.items, list) else []

            if not items_raw:
                return Response({'error': 'Recurring invoice has no items configured'}, status=400)

            items_data = []
            for it in items_raw:
                from apps.inventory.models import Product
                try:
                    product = Product.objects.get(id=it.get('product_id') or it.get('product'), organisation=org)
                except Product.DoesNotExist:
                    continue
                items_data.append({
                    'product_id': product.id,
                    'quantity': Decimal(str(it.get('quantity', 1))),
                    'unit_price': Decimal(str(it.get('unit_price', product.selling_price))),
                    'discount_percent': Decimal(str(it.get('discount_percent', 0))),
                })

            if not items_data:
                return Response({'error': 'No valid products found in recurring template'}, status=400)

            invoice = SaleService.create_sale(
                organisation=org,
                created_by=request.user,
                customer=customer,
                warehouse=warehouse,
                items=items_data,
                payment_method=ri.payment_method if hasattr(ri, 'payment_method') else 'cash',
                notes=ri.notes if hasattr(ri, 'notes') else '',
                # Recurring invoices are billed ahead (subscription-style): create the
                # invoice now regardless of on-hand stock. Stock deduction + GL posting
                # are deferred until the goods are actually fulfilled (call
                # SaleService.fulfill_invoice later). This prevents "Insufficient stock"
                # from blocking generation of an otherwise valid recurring invoice.
                defer_fulfillment=True,
            )

            # Advance next_run_date
            try:
                from dateutil.relativedelta import relativedelta
                from django.utils import timezone as tz
                freq = ri.frequency
                if freq == 'daily':
                    delta = relativedelta(days=1)
                elif freq == 'weekly':
                    delta = relativedelta(weeks=1)
                elif freq == 'monthly':
                    delta = relativedelta(months=1)
                elif freq == 'quarterly':
                    delta = relativedelta(months=3)
                elif freq == 'yearly':
                    delta = relativedelta(years=1)
                else:
                    delta = relativedelta(months=1)
                ri.next_run_date = (ri.next_run_date or tz.localdate()) + delta
                if hasattr(ri, 'occurrences_count'):
                    ri.occurrences_count = (ri.occurrences_count or 0) + 1
                ri.save()
            except Exception:
                pass

            return Response({'message': 'Invoice generated', 'invoice_id': str(invoice.id), 'invoice_number': invoice.invoice_number})
        except (ValueError, DjangoValidationError, DRFValidationError, PermissionDenied) as e:
            # Expected business-rule failures (e.g. insufficient stock, locked
            # period, invalid product). Surface the real message so the user can
            # act on it instead of seeing a generic "unexpected error".
            logger.warning("generate_now rejected: %s", e)
            detail = e.messages[0] if hasattr(e, "messages") and e.messages else str(e)
            return Response({'error': detail or 'Could not generate invoice'}, status=400)
        except Exception as e:
            logger.exception("generate_now failed")
            return _error_response(e, "generate this invoice", 400)



class LocationViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """CRUD for sales locations / branches."""

    serializer_class = LocationSerializer
    permission_classes = [IsStaff, IsOwnerOrAdmin, _ModAccess_sales]

    def get_queryset(self):
        return Location.objects.filter(organisation=self._get_organisation())

    @action(detail=False, methods=["get"], url_path="sales_analytics")
    def sales_analytics(self, request):
        """GET /sales/locations/sales_analytics/?period=month
        Returns revenue totals grouped by sales location (Invoice.location).
        """
        from django.db.models import Sum, Count, DecimalField
        from django.db.models.functions import Coalesce
        import decimal

        org = self._get_organisation()
        period = request.query_params.get("period", "month")

        today = timezone.localdate()
        if period == "today":
            date_from = today
        elif period == "week":
            date_from = today - datetime.timedelta(days=7)
        elif period == "year":
            date_from = today - datetime.timedelta(days=365)
        elif period == "all":
            date_from = None
        else:
            date_from = today - datetime.timedelta(days=30)

        active_statuses = [
            Invoice.Status.CONFIRMED, Invoice.Status.PAID,
            Invoice.Status.PARTIALLY_PAID, Invoice.Status.OVERDUE,
            Invoice.Status.CREDIT,
        ]
        qs = Invoice.objects.filter(organisation=org, status__in=active_statuses)
        if date_from:
            qs = qs.filter(issue_date__gte=date_from)

        location_totals = (
            qs.values("location__id", "location__name")
            .annotate(
                total_revenue=Coalesce(Sum("total_amount"), decimal.Decimal("0"), output_field=DecimalField()),
                invoice_count=Count("id"),
            )
            .order_by("-total_revenue")
        )

        results = []
        for row in location_totals:
            lid = row["location__id"]
            item_qs = SaleItem.objects.filter(
                invoice__organisation=org,
                invoice__status__in=active_statuses,
                invoice__location_id=lid,
            )
            if date_from:
                item_qs = item_qs.filter(invoice__issue_date__gte=date_from)
            top_products = (
                item_qs
                .values("product__name")
                .annotate(
                    units=Coalesce(Sum("quantity"), decimal.Decimal("0"), output_field=DecimalField()),
                    revenue=Coalesce(Sum("line_total"), decimal.Decimal("0"), output_field=DecimalField()),
                )
                .order_by("-revenue")[:5]
            )
            results.append({
                "location_id": str(lid) if lid else None,
                "location_name": row["location__name"] or "No Location",
                "total_revenue": str(row["total_revenue"]),
                "invoice_count": row["invoice_count"],
                "top_products": [
                    {
                        "product_name": p["product__name"],
                        "units_sold": str(p["units"]),
                        "revenue": str(p["revenue"]),
                    }
                    for p in top_products
                ],
            })

        return Response({"period": period, "results": results})
