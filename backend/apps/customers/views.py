import logging

import django_filters
from datetime import date, datetime
from decimal import Decimal
from django.db.models import Sum
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core.idempotency import IdempotencyMixin
from apps.sales.refunds import money_str
from apps.core.mixins import ExportMixin, TenantFilterMixin
from apps.core.permissions import IsStaff
from apps.core.permissions import requires_module
# The owner's per-person ticks, enforced server-side (H-2). Mirrors
# useModuleAccess.ts: owners and admins bypass; for everyone else no
# record means no access, and only what was granted is granted.
_ModAccess_customers = requires_module("customers")

from rest_framework import viewsets

from .models import Customer, CustomerDebit
from .serializers import CustomerSerializer, CustomerDebitSerializer

logger = logging.getLogger(__name__)


class CustomerFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    customer_type = django_filters.ChoiceFilter(choices=Customer.CustomerType.choices)
    is_active = django_filters.BooleanFilter()
    has_outstanding = django_filters.BooleanFilter(method="filter_has_outstanding")

    def filter_has_outstanding(self, queryset, name, value):
        return queryset.filter(outstanding_balance__gt=0) if value else queryset

    class Meta:
        model = Customer
        fields = ["name", "customer_type", "is_active"]


class CustomerViewSet(IdempotencyMixin, ExportMixin, TenantFilterMixin, viewsets.ModelViewSet):
    idempotent_actions = ("create", "record_debit", "set_opening_balance")

    export_filename = 'customers'
    export_fields = [
        ('Name', 'name'),
        ('Email', 'email'),
        ('Phone', 'phone'),
        ('Type', 'customer_type'),
        ('Credit Limit', 'credit_limit'),
        ('Outstanding Balance', 'outstanding_balance'),
        ('Active', lambda o: 'Yes' if o.is_active else 'No'),
    ]
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_customers]
    filterset_class = CustomerFilter
    search_fields = ["name", "code", "email", "phone"]
    ordering_fields = ["name", "outstanding_balance", "created_at"]

    def create(self, request, *args, **kwargs):
        from django.db import IntegrityError, transaction
        from apps.subscriptions.services import SubscriptionService
        from apps.tenancy.models import Organisation
        org = self._get_organisation()
        try:
            with transaction.atomic():
                Organisation.objects.select_for_update().get(pk=org.pk)
                count = Customer.objects.filter(organisation=org).count()
                err = SubscriptionService.get_write_limit_error(org, "max_customers", count)
                if err:
                    return Response({"error": err, "upgrade_required": True}, status=402)
                return super().create(request, *args, **kwargs)
        except IntegrityError:
            return Response({"error": "A customer with this code already exists."}, status=400)

    @action(detail=True, methods=["get"], url_path="statement")
    def statement(self, request, pk=None):
        """GET /customers/{id}/statement/?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD"""
        customer = self.get_object()

        today = date.today()
        first_of_month = today.replace(day=1)

        def parse_date(val, default):
            try:
                return datetime.strptime(val, "%Y-%m-%d").date() if val else default
            except ValueError:
                return default

        date_from = parse_date(request.query_params.get("date_from"), first_of_month)
        date_to   = parse_date(request.query_params.get("date_to"), today)

        from apps.sales.models import Invoice, SalePayment, SaleItem

        invoice_qs = (
            Invoice.objects.filter(
                organisation=request.organisation,
                customer=customer,
                issue_date__gte=date_from,
                issue_date__lte=date_to,
            )
            .exclude(status="voided")
            .order_by("issue_date")
            .select_related("created_by")
            .prefetch_related("items__product")
        )

        invoices = []
        for inv in invoice_qs:
            items = [
                {
                    "product": item.product.name,
                    "qty": str(item.quantity),
                    "unit_cost": str(item.unit_price),
                    "discount_percent": str(item.discount_percent),
                    "discount_amount": str(item.discount_amount),
                    "tax_amount": str(item.tax_amount),
                    "line_total": str(item.line_total),
                }
                for item in inv.items.all()
            ]
            # Use Invoice.sold_by field directly (set at sale creation time, may differ from created_by)
            sold_by = inv.sold_by or (
                f"{inv.created_by.first_name} {inv.created_by.last_name}".strip()
                if inv.created_by else ""
            )
            invoices.append({
                "id": str(inv.id),
                "invoice_number": inv.invoice_number,
                "issue_date": inv.issue_date,
                "due_date": inv.due_date,
                "status": inv.status,
                "total_amount": str(inv.total_amount),
                "discount_amount": str(inv.discount_amount),
                "tax_amount": str(inv.tax_amount),
                # the delivery charge and the VAT on it: inside total_amount / tax_amount, listed so
                # the statement shows the same lines as the invoice
                "shipping_amount": str(inv.shipping_amount),
                "shipping_tax_amount": str(inv.shipping_tax_amount),
                "delivery_vat_included": str(inv.delivery_vat_included),
                "amount_paid": str(inv.amount_paid),
                "amount_due": str(inv.amount_due),
                "sold_by": sold_by,
                "items": items,
            })

        payments_qs = list(
            SalePayment.objects.filter(
                organisation=request.organisation,
                invoice__customer=customer,
                received_at__date__gte=date_from,
                received_at__date__lte=date_to,
            )
            .order_by("received_at")
            .values("id", "invoice__invoice_number", "amount", "method", "received_at", "reference")
        )

        debits_qs = list(
            CustomerDebit.objects.filter(
                organisation=request.organisation,
                customer=customer,
                debit_date__gte=date_from,
                debit_date__lte=date_to,
            )
            .order_by("debit_date")
            .values("id", "amount", "reference", "description", "debit_date")
        )

        total_invoiced   = sum(Decimal(str(i["total_amount"])) for i in invoices)
        total_discounts  = sum(Decimal(str(i["discount_amount"])) for i in invoices)
        total_tax        = sum(Decimal(str(i["tax_amount"])) for i in invoices)
        total_debits     = sum(Decimal(str(d["amount"])) for d in debits_qs)
        total_paid       = sum(Decimal(str(p["amount"])) for p in payments_qs)

        # Payment breakdown by method
        payments_list = [
            {
                "id": str(p["id"]),
                "invoice_number": p["invoice__invoice_number"],
                "amount": str(p["amount"]),
                "method": p["method"],
                "received_at": p["received_at"],
                "reference": p["reference"],
            }
            for p in payments_qs
        ]
        payment_by_method: dict = {}
        for p in payments_list:
            m = p["method"].replace("_", " ").title()
            payment_by_method[m] = str(
                Decimal(payment_by_method.get(m, "0")) + Decimal(p["amount"])
            )

        # Returns / credit notes in the period
        from apps.sales.models import SaleReturn
        returns_qs = list(
            SaleReturn.objects.filter(
                organisation=request.organisation,
                invoice__customer=customer,
                created_at__date__gte=date_from,
                created_at__date__lte=date_to,
            )
            .order_by("created_at")
            .values("id", "invoice__invoice_number", "total_refund", "reason", "created_at")
        )
        total_returns = sum(Decimal(str(r["total_refund"])) for r in returns_qs)

        # Balance brought forward — what the customer owed at the START of
        # date_from, before any of the transactions this statement lists.
        # Derived BACKWARD from customer.outstanding_balance (today's live,
        # always-correct running balance) by undoing everything dated on or
        # after date_from, rather than forward from the take-on: the take-on
        # sets outstanding_balance directly with no separate ledger-row of its
        # own, so there is nothing to "start summing from" — the live balance
        # already has it baked in, whatever it was and whenever it happened.
        # This has no dependency on date_to: opening balance is a snapshot at
        # one instant (the start of the period), so transactions after date_to
        # but before today still have to be undone to land on the right figure.
        future_invoiced = Invoice.objects.filter(
            organisation=request.organisation, customer=customer, issue_date__gte=date_from,
        ).exclude(status="voided").aggregate(t=Sum("total_amount"))["t"] or Decimal("0")
        future_debits = CustomerDebit.objects.filter(
            organisation=request.organisation, customer=customer, debit_date__gte=date_from,
        ).aggregate(t=Sum("amount"))["t"] or Decimal("0")
        future_paid = SalePayment.objects.filter(
            organisation=request.organisation, invoice__customer=customer, received_at__date__gte=date_from,
        ).aggregate(t=Sum("amount"))["t"] or Decimal("0")
        future_returned = SaleReturn.objects.filter(
            organisation=request.organisation, invoice__customer=customer, created_at__date__gte=date_from,
        ).aggregate(t=Sum("total_refund"))["t"] or Decimal("0")
        opening_balance = Decimal(str(customer.outstanding_balance)) - (
            future_invoiced + future_debits - future_paid - future_returned
        )

        return Response({
            "store_credit": self._statement_store_credit(request, customer, date_from, date_to),
            "customer": CustomerSerializer(customer).data,
            "period_start": date_from,
            "period_end": date_to,
            "invoices": invoices,
            "payments": payments_list,
            "debits": [
                {
                    "id": str(d["id"]),
                    "amount": str(d["amount"]),
                    "reference": d["reference"],
                    "description": d["description"],
                    "debit_date": str(d["debit_date"]),
                }
                for d in debits_qs
            ],
            "returns": [
                {
                    "id": str(r["id"]),
                    "invoice_number": r["invoice__invoice_number"],
                    "amount": str(r["total_refund"]),
                    "reason": r["reason"] or "",
                    "created_at": r["created_at"],
                }
                for r in returns_qs
            ],
            "summary": {
                "opening_balance": str(opening_balance),
                "total_invoiced": str(total_invoiced),
                "total_discounts": str(total_discounts),
                "total_tax": str(total_tax),
                "total_debits": str(total_debits),
                "total_returns": str(total_returns),
                "total_charged": str(total_invoiced + total_debits),
                "total_paid": str(total_paid),
                # Now includes the opening balance, so this ties out to
                # customer.outstanding_balance whenever date_to is today — the
                # reviewer's "statement doesn't reconcile" complaint.
                "balance_due": str(opening_balance + total_invoiced + total_debits - total_paid - total_returns),
                "outstanding_balance": str(customer.outstanding_balance),
                "payment_by_method": payment_by_method,
            },
        })

    def _statement_store_credit(self, request, customer, date_from, date_to):
        """The credit the customer holds, kept apart from what they owe so nobody sees a confusing net."""
        from django.db.models import Sum as _Sum
        from .models import StoreCreditMovement
        qs = StoreCreditMovement.objects.filter(organisation=request.organisation, customer=customer)
        before = qs.filter(entry_date__lt=date_from).aggregate(t=_Sum("amount"))["t"] or Decimal("0")
        lines = list(qs.filter(entry_date__gte=date_from, entry_date__lte=date_to).order_by("entry_date", "created_at"))
        running = Decimal(str(before))
        out = []
        for m in lines:
            running += Decimal(str(m.amount))
            out.append({
                "date": m.entry_date.isoformat(), "type": m.kind, "type_label": m.get_kind_display(),
                "amount": money_str(m.amount), "balance": money_str(running), "reference": m.receipt_number or m.source_ref or m.reference,
                "invoice_number": m.invoice.invoice_number if m.invoice_id else "",
            })
        return {
            "opening": money_str(before), "closing": money_str(running), "current": money_str(customer.store_credit), "lines": out,
        }

    @action(detail=True, methods=["get"], url_path="store-credit")
    def store_credit(self, request, pk=None):
        """GET /customers/{id}/store-credit/ — the balance and the movement history (newest first)."""
        from . import store_credit as sc
        customer = self.get_object()
        rows = customer.store_credit_movements.select_related("recorded_by", "invoice")[:500]
        return Response({
            "balance": money_str(sc.balance_of(customer.pk, request.organisation)),
            "movements": [_movement_json(m) for m in rows],
        })

    @action(detail=True, methods=["post"], url_path="store-credit/topups")
    def store_credit_topup(self, request, pk=None):
        """POST /customers/{id}/store-credit/topups/ {amount, method, bank_account, reference, note, date}

        Takes money into the customer's store credit and returns the receipt (SC-xxxx).
        Send an Idempotency-Key header: a retry returns the same receipt, never a second top-up."""
        customer = self.get_object()
        return self.idempotent(request, f"store_credit:topup:{customer.pk}", lambda: self._topup(request, customer))

    def _topup(self, request, customer):
        from datetime import date as _d
        from apps.accounting.models import Account
        from . import store_credit as sc
        d = request.data
        entry_date = None
        if d.get("date"):
            try:
                entry_date = _d.fromisoformat(str(d["date"]))
            except ValueError:
                return Response({"error": "Enter the date as YYYY-MM-DD."}, status=400)
        bank = None
        if d.get("bank_account"):
            bank = Account.objects.filter(pk=d["bank_account"], organisation=request.organisation).first()
            if bank is None:
                return Response({"error": "Choose a bank or cash account from your own chart of accounts."}, status=400)
        try:
            movement = sc.topup(
                request.organisation, customer, d.get("amount"), d.get("method"), actor=request.user,
                bank_account=bank, reference=d.get("reference", ""), note=d.get("note", ""),
                entry_date=entry_date, request=request,
            )
        except sc.StoreCreditError as e:
            return Response({"error": str(e)}, status=400)
        except Exception as e:
            from apps.sales.views import _error_response
            return _error_response(e, "add this store credit")
        return Response({"movement": _movement_json(movement), "receipt": sc.receipt_data(movement)}, status=201)

    @action(detail=True, methods=["get"], url_path=r"store-credit/receipts/(?P<movement_id>[0-9a-f-]+)")
    def store_credit_receipt(self, request, pk=None, movement_id=None):
        """GET /customers/{id}/store-credit/receipts/{movement_id}/ — the receipt again (A4 and 80mm print from this)."""
        from . import store_credit as sc
        from .models import StoreCreditMovement
        customer = self.get_object()
        m = StoreCreditMovement.objects.filter(
            pk=movement_id, organisation=request.organisation, customer=customer,
            kind=StoreCreditMovement.Kind.TOPUP,
        ).select_related("recorded_by", "customer").first()
        if m is None:
            return Response({"error": "Receipt not found."}, status=404)
        return Response(sc.receipt_data(m))

    @action(detail=True, methods=["post"], url_path="store-credit/cash-out")
    def store_credit_cash_out(self, request, pk=None):
        """POST /customers/{id}/store-credit/cash-out/ {amount, method, reason_code, reason_note}

        Pay a customer back unused credit. Needs a second person's approval (the owner approves
        their own at once, flagged self-approved): 202 {outcome: "requested"} until then."""
        customer = self.get_object()
        return self.idempotent(request, f"store_credit:cash_out:{customer.pk}", lambda: self._cash_out(request, customer))

    def _cash_out(self, request, customer):
        from django.core.exceptions import PermissionDenied
        from apps.sales import refunds
        from apps.sales.serializers import RefundRequestSerializer
        try:
            result = refunds.submit_credit_cash_out(
                customer, request.user, request.data.get("amount"), request.data.get("method"),
                request.data.get("reason_code"), request.data.get("reason_note"), request=request,
            )
        except refunds.RefundError as e:
            return Response({"error": str(e)}, status=e.status)
        except PermissionDenied as e:
            return Response({"error": str(e) or "You are not allowed to do this."}, status=403)
        customer.refresh_from_db()
        return Response({
            "outcome": result["outcome"], "refund_request": RefundRequestSerializer(result["request"]).data,
            "balance": money_str(customer.store_credit),
        }, status=202 if result["outcome"] == "requested" else 200)

    @action(detail=True, methods=["post"], url_path="set-opening-balance")
    def set_opening_balance(self, request, pk=None):
        """
        POST /api/v1/customers/<id>/set-opening-balance/
        Body: { amount, side?, as_of_date? }

        GL-correct opening/take-on balance for ONE customer — the "Adjust Opening
        Balance" action. Posts Debit mapped receivable account / Credit Take-On
        Suspense for a debit balance (reversed for a credit balance), matching the
        Beginning Balances wizard's accounting entries, but scoped to this single
        customer so it never disturbs any other party's take-on. Re-posting
        corrects this customer's entry in place.
        """
        from datetime import date as _date
        from apps.accounting.services import AccountingService

        customer = self.get_object()
        org = self._get_organisation()

        as_of_str = request.data.get("as_of_date")
        try:
            as_of = _date.fromisoformat(as_of_str) if as_of_str else _date.today()
        except (ValueError, TypeError):
            return Response({"error": "as_of_date must be YYYY-MM-DD"}, status=400)

        try:
            AccountingService.set_customer_opening_balance(
                org, customer,
                amount=request.data.get("amount", 0),
                side=request.data.get("side"),
                as_of_date=as_of,
                created_by=request.user,
            )
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            logger.exception("Error setting customer opening balance")
            return Response(
                {"error": f"Could not set this customer's opening balance: {type(e).__name__}: {e}"}, status=422
            )

        return Response(CustomerSerializer(customer).data)

    @action(detail=True, methods=["post"], url_path="record_debit")
    def record_debit(self, request, pk=None):
        """POST /customers/{id}/record_debit/  — record a manual debit charge."""
        customer = self.get_object()
        serializer = CustomerDebitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(
            organisation=request.organisation,
            customer=customer,
            recorded_by=request.user,
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


def _movement_json(m):
    return {
        "id": str(m.id), "kind": m.kind, "kind_label": m.get_kind_display(), "amount": money_str(m.amount),
        "balance_after": money_str(m.balance_after), "date": m.entry_date.isoformat(), "created_at": m.created_at,
        "receipt_number": m.receipt_number, "method": m.method, "reference": m.reference, "note": m.note,
        "invoice_id": str(m.invoice_id) if m.invoice_id else None,
        "invoice_number": m.invoice.invoice_number if m.invoice_id else "",
        "source_ref": m.source_ref,
        "recorded_by": (f"{m.recorded_by.first_name} {m.recorded_by.last_name}".strip() or m.recorded_by.email)
        if m.recorded_by_id else "",
    }
