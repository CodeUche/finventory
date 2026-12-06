"""
Gateway settlement endpoints (see gateway_settlement.py).

  GET  /payments/gateway-settlements/unsettled/   card payments still in Gateway clearing
  GET  /payments/gateway-settlements/             settlements recorded
  POST /payments/gateway-settlements/             record one: payment_ids, net_amount, reference ...

Accountant and above may record a settlement; staff may look.
"""

import logging
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounting.exceptions import GLAccountNotConfigured, PeriodLockedError
from apps.core.mixins import TenantFilterMixin
from apps.core.permissions import IsAccountant, IsStaff, requires_module

from . import gateway_settlement
from .gateway_settlement_models import GatewaySettlement

logger = logging.getLogger(__name__)
_ModAccess_sales = requires_module("sales")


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


def settlement_row(s):
    return {
        "id": str(s.id), "provider": s.provider, "reference": s.reference,
        "settlement_date": str(s.settlement_date), "gross_amount": str(s.gross_amount),
        "fee_amount": str(s.fee_amount), "net_amount": str(s.net_amount),
        "payment_count": s.items.count(), "notes": s.notes,
    }


class GatewaySettlementViewSet(TenantFilterMixin, viewsets.ViewSet):
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]

    def list(self, request):
        org = self._get_organisation()
        qs = GatewaySettlement.objects.filter(organisation=org).order_by("-settlement_date", "-created_at")[:200]
        return Response({"results": [settlement_row(s) for s in qs]})

    @action(detail=False, methods=["get"], url_path="unsettled")
    def unsettled(self, request):
        org = self._get_organisation()
        rows = []
        total = Decimal("0")
        for p in gateway_settlement.unsettled_payments(org, request.query_params.get("provider")):
            total += p.cash_received
            rows.append({
                "id": str(p.id), "invoice_number": p.invoice.invoice_number,
                "customer_name": p.invoice.customer.name if p.invoice.customer_id else "Walk-in",
                "amount": str(p.cash_received), "provider": p.gateway_provider,
                "reference": p.reference, "received_at": p.received_at.isoformat(),
            })
        return Response({"results": rows, "total": str(total)})

    def create(self, request):
        org = self._get_organisation()
        if not IsAccountant().has_permission(request, self):
            return Response({"error": "Ask an accountant, manager or owner to record a settlement."}, status=403)
        bank = None
        if request.data.get("bank_account_id"):
            from apps.accounting.models import Account
            bank = Account.objects.filter(
                organisation=org, id=request.data["bank_account_id"], is_deleted=False).first()
            if bank is None:
                return Response({"error": "Bank account not found."}, status=404)
        when = None
        if request.data.get("settlement_date"):
            try:
                when = date.fromisoformat(str(request.data["settlement_date"])[:10])
            except ValueError:
                raise ValidationError({"settlement_date": "Enter a date as YYYY-MM-DD."})
        try:
            s = gateway_settlement.settle(
                org, request.data.get("payment_ids") or [], _dec(request.data.get("net_amount"), "net_amount", True),
                request.user, provider=request.data.get("provider", ""), reference=request.data.get("reference", ""),
                settlement_date=when, fee_amount=_dec(request.data.get("fee_amount"), "fee_amount"),
                bank_account=bank, notes=request.data.get("notes", ""))
        except (ValueError, DjangoValidationError, PeriodLockedError, GLAccountNotConfigured) as exc:
            msg = exc.messages[0] if isinstance(exc, DjangoValidationError) else str(exc)
            return Response({"error": msg}, status=422)
        s.refresh_from_db()
        return Response(settlement_row(s), status=201)
