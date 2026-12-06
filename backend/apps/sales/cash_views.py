"""
Endpoints for work package D: tax customers withheld, cheques, bank deposits.

  GET  /sales/withholding/proposal/?invoice=&amount=&payment_type=[&payee_type=&payment_date=]|wht_rate_id=|rate_percent=
  GET  /sales/withholding/payment-types/        kinds of payment in the rate schedule, with today's rates
  GET  /sales/withholding/                      list (?status=outstanding|supported|written_off, ?due_for_write_off=1)
  POST /sales/withholding/{id}/support/         the customer's credit note arrived
  POST /sales/withholding/{id}/write-off/       manager: give up on it (after the write-off period)
  GET  /sales/cheques/undeposited/              cheques not yet banked
  POST /sales/cheques/deposit/                  make bank deposit (one batch = one slip)
  POST /sales/cheques/{payment_id}/bounce/      the cheque bounced
  GET  /sales/bank-deposits/                    deposits made

Every queryset is scoped to the requesting organisation; an id from another
organisation answers 404, never a leak.
"""

import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounting.exceptions import GLAccountNotConfigured, PeriodLockedError
from apps.core.mixins import TenantFilterMixin
from apps.core.permissions import IsAccountant, IsManager, IsStaff, requires_module
from apps.core.utils import clean_uuid_param

from . import cash_handling, rules, withholding
from .cash_models import BankDeposit, SaleWithholding
from .models import Invoice, SalePayment

logger = logging.getLogger(__name__)
_ModAccess_sales = requires_module("sales")


def _s(value):
    return None if value is None else str(value)


def _dec(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ValidationError({field: "This field is required."})
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValidationError({field: "Enter a number."})
    if not number.is_finite():          # NaN and Infinity are not amounts
        raise ValidationError({field: "Enter a number."})
    return number


def _date(value, field):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ValidationError({field: "Enter a date as YYYY-MM-DD."})


def _refuse(exc):
    """A refusal we wrote is shown to the person; anything else gets a generic line."""
    if isinstance(exc, ValidationError):         # a bad request field: let DRF answer 400 for it
        raise exc
    if isinstance(exc, (ValueError, DjangoValidationError, PeriodLockedError, GLAccountNotConfigured)):
        msg = exc.messages[0] if isinstance(exc, DjangoValidationError) else str(exc)
        return Response({"error": msg}, status=422)
    logger.exception("cash handling action failed")
    return Response({"error": "That did not go through. Please try again."}, status=500)


def withholding_row(w, today=None):
    today = today or timezone.localdate()
    due = withholding.write_off_due_date(w)
    return {
        "id": str(w.id),
        "invoice": str(w.invoice_id),
        "invoice_number": w.invoice.invoice_number,
        "customer_name": w.invoice.customer.name if w.invoice.customer_id else "Walk-in",
        "payment": str(w.payment_id),
        "withheld_on": str(w.withheld_on),
        "rate_percent": _s(w.rate_percent),
        "base_amount": _s(w.base_amount),
        "proposed_amount": _s(w.proposed_amount),
        "amount": _s(w.amount),
        "payer_tin": w.payer_tin,
        "certificate_reference": w.certificate_reference,
        "certificate_date": _s(w.certificate_date),
        "status": w.status,
        "status_label": w.get_status_display(),
        "credit_note_outstanding": w.status == SaleWithholding.Status.OUTSTANDING,
        "write_off_due_date": str(due),
        "can_write_off": w.status == SaleWithholding.Status.OUTSTANDING and today >= due,
        "write_off_reason": w.write_off_reason,
        "notes": w.notes,
    }


class WithholdingViewSet(TenantFilterMixin, viewsets.ViewSet):
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]

    def _qs(self):
        return SaleWithholding.objects.filter(
            organisation=self._get_organisation()).select_related("invoice", "invoice__customer")

    def list(self, request):
        qs = self._qs().order_by("-withheld_on", "-created_at")
        st = request.query_params.get("status")
        if st:
            qs = qs.filter(status=st)
        rows = [withholding_row(w) for w in qs[:500]]
        if request.query_params.get("due_for_write_off") in ("1", "true"):
            rows = [r for r in rows if r["can_write_off"]]
        outstanding = self._qs().filter(status=SaleWithholding.Status.OUTSTANDING)
        total = sum((w.amount for w in outstanding), Decimal("0"))
        return Response({
            "results": rows,
            "outstanding_count": outstanding.count(),
            "outstanding_total": str(total),
            "write_off_months": rules.wht_write_off_months(),
        })

    @action(detail=False, methods=["get"], url_path="payment-types")
    def payment_types(self, request):
        """The kinds of payment in the organisation's rate schedule with today's two rates. Open to
        anyone who can record a sales receipt (the schedule screen itself stays accountant-only)."""
        return Response({"results": withholding.schedule_choices(self._get_organisation())})

    @action(detail=False, methods=["get"], url_path="proposal")
    def proposal(self, request):
        org = self._get_organisation()
        invoice_id = request.query_params.get("invoice")
        invoice = Invoice.objects.filter(organisation=org, id=clean_uuid_param(invoice_id, "invoice")).first() \
            if invoice_id else None
        if invoice is None:
            return Response({"error": "Invoice not found."}, status=404)
        amount = _dec(request.query_params.get("amount"), "amount", required=True)
        if amount <= 0:
            raise ValidationError({"amount": "Enter an amount above zero."})
        payment_type = (request.query_params.get("payment_type") or "").strip()[:30] or None
        payee_type = request.query_params.get("payee_type") or "company"
        if payee_type not in withholding.PAYEE_TYPES:
            raise ValidationError({"payee_type": "Use company or individual."})
        payment_date = _date(request.query_params.get("payment_date"), "payment_date")
        try:
            calc = withholding.propose(
                invoice, amount, request.query_params.get("wht_rate_id") or None,
                request.query_params.get("rate_percent") or None,
                payment_type=payment_type, payee_type=payee_type, payment_date=payment_date)
        except (ValueError, DjangoValidationError) as exc:
            return Response({"error": str(exc)}, status=422)
        entered = _dec(request.query_params.get("entered_amount"), "entered_amount")
        warning = ""
        if entered is not None and abs(entered - calc["proposed_amount"]) > Decimal("0.01"):
            warning = (f"{calc['rate_percent']}% of the amount before VAT ({calc['base_amount']:,.2f}) is "
                       f"{calc['proposed_amount']:,.2f}, not {entered:,.2f}. Check the figure on the "
                       f"customer's credit note.")
        return Response({
            "base_amount": str(calc["base_amount"]), "rate_percent": str(calc["rate_percent"]),
            "proposed_amount": str(calc["proposed_amount"]), "cash_to_receive": str(calc["cash_to_receive"]),
            "rate_source": calc["rate_source"], "payment_type": payment_type, "payee_type": payee_type,
            "warning": warning,
        })

    @action(detail=True, methods=["post"], url_path="support", permission_classes=[IsAuthenticated, IsAccountant, _ModAccess_sales])
    def support(self, request, pk=None):
        row = self._qs().filter(pk=pk).first()
        if row is None:
            return Response({"error": "Not found."}, status=404)
        try:
            row = withholding.mark_supported(
                row, request.user, request.data.get("certificate_reference", ""),
                _date(request.data.get("certificate_date"), "certificate_date"),
                request.data.get("payer_tin", ""))
        except Exception as exc:
            return _refuse(exc)
        return Response(withholding_row(row))

    @action(detail=True, methods=["post"], url_path="write-off", permission_classes=[IsAuthenticated, IsManager, _ModAccess_sales])
    def write_off(self, request, pk=None):
        row = self._qs().filter(pk=pk).first()
        if row is None:
            return Response({"error": "Not found."}, status=404)
        try:
            row = withholding.write_off(row, request.user, request.data.get("reason", ""))
        except Exception as exc:
            return _refuse(exc)
        return Response(withholding_row(row))


def cheque_row(p):
    return {
        "id": str(p.id), "invoice": str(p.invoice_id), "invoice_number": p.invoice.invoice_number,
        "customer_name": p.invoice.customer.name if p.invoice.customer_id else "Walk-in",
        "amount": _s(p.cash_received), "gross_amount": _s(p.amount), "wht_amount": _s(p.wht_amount),
        "cheque_number": p.cheque_number or p.reference, "received_at": p.received_at.isoformat(),
        "cheque_status": p.cheque_status,
    }


class ChequeViewSet(TenantFilterMixin, viewsets.ViewSet):
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]

    @action(detail=False, methods=["get"], url_path="undeposited")
    def undeposited(self, request):
        org = self._get_organisation()
        rows = [cheque_row(p) for p in cash_handling.undeposited_cheques(org)]
        return Response({"results": rows, "total": str(sum((Decimal(r["amount"]) for r in rows), Decimal("0")))})

    @action(detail=False, methods=["post"], url_path="deposit", permission_classes=[IsAuthenticated, IsAccountant, _ModAccess_sales])
    def deposit(self, request):
        org = self._get_organisation()
        bank = None
        if request.data.get("bank_account_id"):
            from apps.accounting.models import Account
            bank = Account.objects.filter(
                organisation=org, id=request.data["bank_account_id"], is_deleted=False).first()
            if bank is None:
                return Response({"error": "Bank account not found."}, status=404)
        try:
            dep = cash_handling.deposit_cheques(
                org, request.data.get("payment_ids") or [], request.user,
                deposit_date=_date(request.data.get("deposit_date"), "deposit_date"),
                slip_reference=request.data.get("slip_reference", ""),
                expected_total=_dec(request.data.get("slip_total"), "slip_total"),
                bank_account=bank, notes=request.data.get("notes", ""))
        except Exception as exc:
            return _refuse(exc)
        return Response(deposit_row(dep), status=201)

    @action(detail=True, methods=["post"], url_path="bounce", permission_classes=[IsAuthenticated, IsAccountant, _ModAccess_sales])
    def bounce(self, request, pk=None):
        org = self._get_organisation()
        payment = SalePayment.objects.filter(organisation=org, pk=pk).first()
        if payment is None:
            return Response({"error": "Not found."}, status=404)
        try:
            payment = cash_handling.bounce_cheque(
                payment, request.user, reason=request.data.get("reason", ""),
                bank_charge=_dec(request.data.get("bank_charge"), "bank_charge") or Decimal("0"),
                bounce_date=_date(request.data.get("bounce_date"), "bounce_date"))
        except Exception as exc:
            return _refuse(exc)
        payment = SalePayment.objects.select_related("invoice", "invoice__customer").get(pk=payment.pk)
        return Response(cheque_row(payment))


def deposit_row(d):
    return {
        "id": str(d.id), "deposit_date": str(d.deposit_date), "slip_reference": d.slip_reference,
        "total": _s(d.total), "notes": d.notes, "cheque_count": d.payments.count(),
    }


class BankDepositViewSet(TenantFilterMixin, viewsets.ViewSet):
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]

    def list(self, request):
        org = self._get_organisation()
        qs = BankDeposit.objects.filter(organisation=org).order_by("-deposit_date", "-created_at")[:200]
        return Response({"results": [deposit_row(d) for d in qs]})
