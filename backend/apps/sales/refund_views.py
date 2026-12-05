"""Refund approval requests and payouts (money going back to customers).

GET  /sales/refund-requests/                 list (managers: all; others: their own)
GET  /sales/refund-requests/{id}/
POST /sales/refund-requests/{id}/approve/    manager / admin / owner (see apps.sales.refunds.can_decide)
POST /sales/refund-requests/{id}/reject/     {note}  (the person who asked may withdraw it)
GET  /sales/refund-payouts/                  ?status=open|pending|failed|refunded|paid
GET  /sales/refund-payouts/summary/          counts for the dashboard
POST /sales/refund-payouts/{id}/mark_done/   {done_on, provider_reference}  manager+
POST /sales/refund-payouts/{id}/mark_failed/ {note}                          manager+
"""

import datetime

from django.core.exceptions import PermissionDenied
from django.db.models import Count, Sum
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core.idempotency import IdempotencyMixin
from apps.core.mixins import TenantFilterMixin
from apps.core.permissions import IsStaff, requires_module
from apps.core.utils import clean_uuid_param
from apps.core.throttles import ExemptibleUserRateThrottle, FinancialWriteThrottle

from . import refunds
from .models import RefundPayout, RefundRequest
from .serializers import RefundPayoutSerializer, RefundRequestSerializer

_ModAccess_sales = requires_module("sales")


def _refusal(exc):
    return Response({"error": str(exc)}, status=getattr(exc, "status", 422))


def _forbidden(exc):
    return Response({"error": str(exc) or "You are not allowed to do this."}, status=403)


class RefundRequestViewSet(IdempotencyMixin, TenantFilterMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = RefundRequestSerializer
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]
    throttle_classes = [FinancialWriteThrottle, ExemptibleUserRateThrottle]

    def get_queryset(self):
        org = self._get_organisation()
        refunds.expire_stale(org)
        qs = RefundRequest.objects.filter(organisation=org).select_related("requested_by", "decided_by")
        if not refunds.is_manager_or_above(self.request.user, org):
            qs = qs.filter(requested_by=self.request.user)      # a cashier sees only their own requests
        params = self.request.query_params
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("kind"):
            qs = qs.filter(kind=params["kind"])
        if params.get("invoice"):
            qs = qs.filter(invoice_id=clean_uuid_param(params["invoice"], "invoice"))
        return qs

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        req = self.get_object()
        return self.idempotent(request, f"refund_request:approve:{pk}", lambda: self._approve(request, req))

    def _approve(self, request, req):
        try:
            done = refunds.decide_approve(req, request.user, request=request)
        except refunds.RefundError as e:
            return _refusal(e)
        except PermissionDenied as e:
            return _forbidden(e)
        except ValueError as e:
            return Response({"error": str(e)}, status=422)
        return Response(RefundRequestSerializer(done).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        req = self.get_object()
        try:
            done = refunds.decide_reject(req, request.user, request.data.get("note"))
        except refunds.RefundError as e:
            return _refusal(e)
        except PermissionDenied as e:
            return _forbidden(e)
        return Response(RefundRequestSerializer(done).data)


class RefundPayoutViewSet(IdempotencyMixin, TenantFilterMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = RefundPayoutSerializer
    permission_classes = [IsAuthenticated, IsStaff, _ModAccess_sales]
    throttle_classes = [FinancialWriteThrottle, ExemptibleUserRateThrottle]

    def get_queryset(self):
        org = self._get_organisation()
        qs = RefundPayout.objects.filter(organisation=org).select_related("customer", "invoice")
        params = self.request.query_params
        status = params.get("status")
        if status == "open":
            qs = qs.filter(status__in=("pending", "failed"))
        elif status:
            qs = qs.filter(status=status)
        if params.get("invoice"):
            qs = qs.filter(invoice_id=clean_uuid_param(params["invoice"], "invoice"))
        return qs

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Counts for the dashboard: refunds waiting at the provider, failed, and approvals waiting."""
        org = self._get_organisation()
        refunds.expire_stale(org)
        rows = (
            RefundPayout.objects.filter(organisation=org, status__in=("pending", "failed"))
            .values("status").annotate(n=Count("id"), total=Sum("amount"))
        )
        out = {"pending": 0, "failed": 0, "pending_amount": "0.00", "failed_amount": "0.00", "approvals_waiting": 0}
        for r in rows:
            out[r["status"]] = r["n"]
            out[r["status"] + "_amount"] = refunds.money_str(r["total"])
        if refunds.is_manager_or_above(request.user, org):
            out["approvals_waiting"] = RefundRequest.objects.filter(
                organisation=org, status="pending", expires_at__gt=timezone.now(),
            ).exclude(requested_by=request.user).count()
        return Response(out)

    @action(detail=True, methods=["post"])
    def mark_done(self, request, pk=None):
        payout = self.get_object()
        return self.idempotent(request, f"refund_payout:done:{pk}", lambda: self._mark_done(request, payout))

    def _mark_done(self, request, payout):
        raw = request.data.get("done_on")
        try:
            done_on = datetime.date.fromisoformat(str(raw)) if raw else None
        except ValueError:
            return Response({"error": "Enter the date as YYYY-MM-DD."}, status=400)
        try:
            done = refunds.mark_refund_done(
                payout.pk, request.user, request.organisation, done_on, request.data.get("provider_reference"))
        except refunds.RefundError as e:
            return _refusal(e)
        except PermissionDenied as e:
            return _forbidden(e)
        except Exception as e:
            from .views import _error_response
            return _error_response(e, "confirm this refund")
        return Response(RefundPayoutSerializer(done).data)

    @action(detail=True, methods=["post"])
    def mark_failed(self, request, pk=None):
        payout = self.get_object()
        try:
            done = refunds.mark_refund_failed(payout.pk, request.user, request.organisation, request.data.get("note"))
        except refunds.RefundError as e:
            return _refusal(e)
        except PermissionDenied as e:
            return _forbidden(e)
        return Response(RefundPayoutSerializer(done).data)
