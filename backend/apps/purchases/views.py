from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core.mixins import ExportMixin, TenantFilterMixin
from apps.core.permissions import IsStaff, plan_requires
from apps.core.permissions import requires_module
# The owner's per-person ticks, enforced server-side (H-2). Mirrors
# useModuleAccess.ts: owners and admins bypass; for everyone else no
# record means no access, and only what was granted is granted.
_ModAccess_purchases = requires_module("purchases")


_PlanPurchases = plan_requires('purchases')

from .models import PurchaseOrder
from .serializers import PurchaseOrderSerializer, ReceiveItemSerializer, SupplierInvoiceSerializer
from .services import PurchaseInvoiceService, PurchaseService


class PurchaseOrderViewSet(ExportMixin, TenantFilterMixin, viewsets.ModelViewSet):
    idempotent_actions = ("create", "receive", "record_invoice", "quick_receive", "convert_to_bill")

    export_filename = 'purchase_orders'
    export_fields = [
        ('PO #', 'po_number'),
        ('Order Date', 'order_date'),
        ('Supplier', lambda o: o.supplier.name if o.supplier else 'Walk-in'),
        ('Status', 'status'),
        ('Total', 'total'),
        ('Notes', 'notes'),
    ]
    """
    Manage purchase orders.

    POST /purchases/orders/{id}/receive/ — Mark goods as received.
    """

    queryset = PurchaseOrder.objects.select_related("supplier", "warehouse").prefetch_related("items__product")
    serializer_class = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated, IsStaff, _PlanPurchases, _ModAccess_purchases]
    filterset_fields = ["status", "supplier"]
    search_fields = ["po_number", "supplier__name"]
    ordering_fields = ["order_date", "total_amount"]

    def get_queryset(self):
        org = self._get_organisation()
        qs = PurchaseOrder.objects.filter(organisation=org).select_related("supplier", "warehouse").prefetch_related("items__product", "bills_from_po")
        date_from = self.request.query_params.get('date_from')
        date_to = self.request.query_params.get('date_to')
        if date_from:
            qs = qs.filter(order_date__gte=date_from)
        if date_to:
            qs = qs.filter(order_date__lte=date_to)
        return qs

    # Statuses that may only be reached through receive_purchase_order(), which
    # is the sole path that records the stock movement and creates the supplier
    # Bill. Setting either directly would leave the PO reading as delivered
    # while no goods entered inventory and nothing reached the ledger (H-5).
    RECEIPT_DRIVEN_STATUSES = {
        PurchaseOrder.Status.RECEIVED,
        PurchaseOrder.Status.PARTIALLY_RECEIVED,
    }

    def update(self, request, *args, **kwargs):
        self._reject_receipt_driven_status(request)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._reject_receipt_driven_status(request)
        return super().partial_update(request, *args, **kwargs)

    def _reject_receipt_driven_status(self, request):
        """
        Block direct writes to receipt-driven statuses.

        Only these two are refused: the PO edit dialog legitimately PATCHes
        status for draft/sent/closed/canceled, so rejecting the whole field
        would break an existing screen for no security gain.
        """
        new_status = request.data.get("status")
        if new_status and new_status in self.RECEIPT_DRIVEN_STATUSES:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({
                "status": (
                    "Goods receipt cannot be recorded by editing the status. "
                    "Use the Receive action so stock and the supplier bill are "
                    "updated together."
                )
            })

    def perform_create(self, serializer):
        import logging
        logger = logging.getLogger(__name__)
        try:
            org = self._get_organisation()
            po_number = PurchaseOrder.generate_number(org)
            serializer.save(
                organisation=org,
                po_number=po_number,
                created_by=self.request.user,
            )
        except Exception as exc:
            logger.exception("PurchaseOrder create failed: %s", exc)
            from rest_framework.exceptions import ValidationError
            raise ValidationError({"error": f"[{type(exc).__name__}] {exc}"})

    @action(detail=True, methods=["post"], url_path="clear_receipt")
    def clear_receipt(self, request, pk=None):
        """POST /api/v1/purchases/orders/{id}/clear_receipt/ — remove the attached receipt."""
        po = self.get_object()
        po.receipt.delete(save=True)
        return Response({"receipt": None})

    @action(detail=True, methods=["post"])
    def receive(self, request, pk=None):
        """POST /api/v1/purchases/orders/{id}/receive/"""
        po = self.get_object()
        serializer = ReceiveItemSerializer(data=request.data.get("items", []), many=True)
        serializer.is_valid(raise_exception=True)

        # The day the goods arrived (optional, default today). The receipt entry is dated then.
        receipt_date = None
        raw_date = request.data.get("receipt_date")
        if raw_date:
            from datetime import date as _date
            try:
                receipt_date = _date.fromisoformat(str(raw_date))
            except ValueError:
                return Response({"error": "receipt_date must be YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            po = PurchaseService.receive_purchase_order(po, serializer.validated_data, request.user, receipt_date=receipt_date)
        except ValueError as exc:
            # Over-receipt or a closed order — the service is the single place
            # both receive paths are checked (NEW-12).
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PurchaseOrderSerializer(po).data)

    @action(detail=False, methods=["get"], url_path="received-not-invoiced")
    def received_not_invoiced(self, request):
        """GET /api/v1/purchases/orders/received-not-invoiced/
        Goods that arrived but the supplier has not invoiced yet (Goods Received Not Invoiced).
        The VAT on them is not booked until the invoice arrives."""
        org = self._get_organisation()
        rows = PurchaseInvoiceService.received_not_invoiced(org)
        from decimal import Decimal
        return Response({
            "count": len(rows),
            "total_value": str(sum((Decimal(r["value_not_invoiced"]) for r in rows), Decimal("0"))),
            "results": rows,
            "note": "No VAT is booked on these goods until the supplier's invoice is recorded.",
        })

    @action(detail=True, methods=["get"], url_path="invoice-proposal")
    def invoice_proposal(self, request, pk=None):
        """GET /api/v1/purchases/orders/{id}/invoice-proposal/?reference=
        The supplier invoice as it should look if it matches the order, for goods received and not invoiced."""
        po = self.get_object()
        lines = PurchaseInvoiceService.proposal(po, reference=request.query_params.get("reference", ""))
        return Response({"purchase_order": po.po_number, "supplier_id": str(po.supplier_id) if po.supplier_id else None,
                         "supplier_name": po.supplier.name if po.supplier_id else "", "lines": lines})

    @action(detail=True, methods=["post"], url_path="record-invoice")
    def record_invoice(self, request, pk=None):
        """POST /api/v1/purchases/orders/{id}/record-invoice/
        The supplier's invoice for goods already received: clears Goods Received Not Invoiced, books
        the input VAT (or adds it to cost when not claimable) and the amount owed."""
        from django.core.exceptions import PermissionDenied
        from apps.bills.serializers import BillSerializer
        po = self.get_object()
        ser = SupplierInvoiceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        try:
            bill = PurchaseInvoiceService.record(
                po, [dict(l, po_item_id=l["po_item_id"]) for l in d["lines"]],
                d["issue_date"], d["due_date"], d.get("reference", ""), request.user, notes=d.get("notes", ""))
        except (ValueError, PermissionDenied) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(BillSerializer(bill).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="convert-to-bill")
    def convert_to_bill(self, request, pk=None):
        """
        POST /api/v1/purchases/orders/{id}/convert-to-bill/

        Bill the supplier for this PO's full ordered value before any goods
        have been physically received — for when the invoice arrives first.
        See PurchaseService.convert_to_bill for the accounting behind it.
        """
        po = self.get_object()
        try:
            po = PurchaseService.convert_to_bill(po, request.user)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PurchaseOrderSerializer(po).data)

    @action(detail=True, methods=["post"], url_path="quick-receive")
    def quick_receive(self, request, pk=None):
        """
        POST /api/v1/purchases/orders/{id}/quick-receive/
        Receive all unreceived items at their ordered quantities in one click.
        Called from the notification bell "Mark as Received" button.
        """
        po = self.get_object()
        closed = {PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.CLOSED, PurchaseOrder.Status.CANCELED}
        if po.status in closed:
            return Response({"error": "This PO has already been fully received or closed."}, status=status.HTTP_400_BAD_REQUEST)

        items = []
        for item in po.items.all():
            remaining = item.quantity_ordered - item.quantity_received
            if remaining > 0:
                items.append({"item_id": str(item.id), "quantity_received": float(remaining)})

        if not items:
            return Response({"error": "All items on this PO have already been received."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            po = PurchaseService.receive_purchase_order(po, items, request.user)
        except ValueError as exc:
            # This path computes its own remaining quantities and already screens
            # closed orders, so it should not trip the service guard — caught so
            # that if it ever does, the caller gets the reason rather than a 500.
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PurchaseOrderSerializer(po).data)

    @action(detail=False, methods=["get"], url_path="eta-alerts")
    def eta_alerts(self, request):
        """
        GET /api/v1/purchases/orders/eta-alerts/
        Returns POs grouped by delivery urgency:
          - arriving_tomorrow: expected_date = tomorrow, still pending
          - due_today:         expected_date = today, still pending
          - overdue:           expected_date < today, still pending (up to 20, oldest first)
        Only returns POs with an expected_date set; draft/sent/partially_received statuses only.
        """
        from datetime import date, timedelta
        from decimal import Decimal

        org = self._get_organisation()
        today = date.today()
        tomorrow = today + timedelta(days=1)
        pending = [
            PurchaseOrder.Status.DRAFT,
            PurchaseOrder.Status.SENT,
            PurchaseOrder.Status.PARTIALLY_RECEIVED,
        ]

        base_qs = PurchaseOrder.objects.filter(
            organisation=org,
            status__in=pending,
            expected_date__isnull=False,
        ).select_related("supplier").prefetch_related("items")

        def _fmt(po, as_of=today):
            return {
                "id": str(po.id),
                "po_number": po.po_number,
                "supplier_name": po.supplier.name if po.supplier else "Walk-in",
                "expected_date": str(po.expected_date),
                "days_overdue": max(0, (as_of - po.expected_date).days),
                "item_count": po.items.count(),
                "total_amount": str(po.total_amount),
            }

        arriving_tomorrow = [_fmt(p) for p in base_qs.filter(expected_date=tomorrow)]
        due_today = [_fmt(p) for p in base_qs.filter(expected_date=today)]
        overdue = [_fmt(p) for p in base_qs.filter(expected_date__lt=today).order_by("expected_date")[:20]]

        return Response({
            "arriving_tomorrow": arriving_tomorrow,
            "due_today": due_today,
            "overdue": overdue,
        })


from .models import PurchaseReturn  # noqa: E402
from .serializers import PurchaseReturnSerializer  # noqa: E402
from .services import PurchaseReturnService  # noqa: E402


class PurchaseReturnViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """List/create supplier purchase returns. Returns are immutable once created."""

    idempotent_actions = ("create",)

    serializer_class = PurchaseReturnSerializer
    permission_classes = [IsAuthenticated, IsStaff, _PlanPurchases, _ModAccess_purchases]
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ["supplier", "purchase_order"]
    search_fields = ["return_number", "supplier__name", "purchase_order__po_number"]

    def get_queryset(self):
        org = self._get_organisation()
        qs = (PurchaseReturn.objects.filter(organisation=org)
              .select_related("supplier", "purchase_order")
              .prefetch_related("items__product"))
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")
        if date_from:
            qs = qs.filter(return_date__gte=date_from)
        if date_to:
            qs = qs.filter(return_date__lte=date_to)
        return qs

    def create(self, request, *args, **kwargs):
        from apps.inventory.models import Product
        org = self._get_organisation()
        po_id = request.data.get("purchase_order_id") or request.data.get("purchase_order")
        items = request.data.get("items") or []
        try:
            po = PurchaseOrder.objects.get(id=po_id, organisation=org)
        except PurchaseOrder.DoesNotExist:
            return Response({"error": "Purchase order not found"}, status=404)
        try:
            pret = PurchaseReturnService.process_return(
                org, po, items,
                return_date=request.data.get("return_date") or None,
                refund_method=request.data.get("refund_method", "ap"),
                reason=request.data.get("reason", ""),
                created_by=request.user,
            )
        except (ValueError, Product.DoesNotExist) as e:
            return Response({"error": str(e)}, status=422)
        except Exception as e:
            return Response({"error": f"Could not process return: {type(e).__name__}: {e}"}, status=422)
        return Response(PurchaseReturnSerializer(pret).data, status=status.HTTP_201_CREATED)
