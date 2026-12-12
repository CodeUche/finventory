"""Sales serializers."""

from decimal import Decimal

from rest_framework import serializers

from .models import (
    Invoice, InvoiceFolder, Location, RefundAuditEntry, RefundPayout, RefundRequest, SaleItem, SalePayment,
    RecurringInvoice, SaleReturn, SaleReturnItem,
)


class LocationSerializer(serializers.ModelSerializer):
    manager_name = serializers.SerializerMethodField()

    class Meta:
        model = Location
        fields = ["id", "name", "address", "phone", "manager", "manager_name", "is_active", "created_at"]
        read_only_fields = ["id", "created_at"]

    def get_manager_name(self, obj):
        if obj.manager:
            return f"{obj.manager.first_name} {obj.manager.last_name}".strip() or obj.manager.email
        return None


class InvoiceFolderSerializer(serializers.ModelSerializer):
    children_count = serializers.SerializerMethodField()
    invoices_count = serializers.SerializerMethodField()
    ancestors = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceFolder
        fields = ['id', 'name', 'description', 'folder_date', 'parent',
                  'children_count', 'invoices_count', 'ancestors', 'created_at']
        read_only_fields = ['id', 'created_at']

    def get_children_count(self, obj):
        annotated = getattr(obj, '_children_count', None)
        if annotated is not None:
            return annotated
        return obj.children.filter(is_deleted=False).count() if hasattr(obj, 'children') else 0

    def get_invoices_count(self, obj):
        annotated = getattr(obj, '_invoices_count', None)
        if annotated is not None:
            return annotated
        return obj.invoices.filter(is_deleted=False).count() if hasattr(obj, 'invoices') else 0

    def get_ancestors(self, obj):
        return obj.get_ancestors()


class SaleItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_sku = serializers.CharField(source="product.sku", read_only=True)

    class Meta:
        model = SaleItem
        fields = [
            "id", "product", "product_name", "product_sku",
            "batch", "quantity", "quantity_returned", "unit_price",
            "discount_percent", "discount_amount", "adjustment_amount",
            "tax_rate", "tax_amount", "line_total", "cost_of_goods", "modifiers",
            "delivery_share", "delivery_tax",
        ]
        read_only_fields = ["id", "quantity_returned", "discount_amount", "adjustment_amount", "tax_amount", "line_total", "cost_of_goods",
                            "delivery_share", "delivery_tax"]


class SalePaymentSerializer(serializers.ModelSerializer):
    # 0.4.3: `amount` is what was settled against the invoice (the gross). If the
    # customer withheld tax, `wht_amount` is that tax and `cash_received` what arrived.
    cash_received = serializers.DecimalField(max_digits=15, decimal_places=4, read_only=True)

    class Meta:
        model = SalePayment
        fields = ["id", "amount", "method", "reference", "received_at", "notes",
                  "wht_amount", "cash_received", "cheque_number", "cheque_status", "via_gateway"]
        read_only_fields = ["id", "received_at", "wht_amount", "cheque_status", "via_gateway"]


def _person(user):
    if not user:
        return None
    return f"{user.first_name} {user.last_name}".strip() or user.email


class RefundRequestSerializer(serializers.ModelSerializer):
    requested_by_name = serializers.SerializerMethodField()
    decided_by_name = serializers.SerializerMethodField()
    reason_label = serializers.SerializerMethodField()
    invoice_id = serializers.UUIDField(read_only=True, allow_null=True)
    customer_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = RefundRequest
        fields = [
            "id", "kind", "status", "invoice_id", "customer_id", "document_number", "amount", "refund_method",
            "reason_code", "reason_label", "reason_note", "requested_by", "requested_by_name", "requested_at",
            "decided_by", "decided_by_name", "decided_at", "decision_note", "self_approved", "expires_at",
        ]
        read_only_fields = fields

    def get_requested_by_name(self, obj):
        return _person(obj.requested_by)

    def get_decided_by_name(self, obj):
        return _person(obj.decided_by)

    def get_reason_label(self, obj):
        from .refunds import REASON_LABELS
        return REASON_LABELS.get(obj.reason_code, obj.reason_code)


class RefundPayoutSerializer(serializers.ModelSerializer):
    status_label = serializers.SerializerMethodField()
    invoice_id = serializers.UUIDField(read_only=True, allow_null=True)
    customer_name = serializers.SerializerMethodField()

    class Meta:
        model = RefundPayout
        fields = [
            "id", "invoice_id", "document_number", "customer", "customer_name", "amount", "method", "status",
            "status_label", "provider_reference", "done_on", "confirmed_at", "failure_note", "created_at",
        ]
        read_only_fields = fields

    def get_status_label(self, obj):
        # never "Refunded" before a person confirmed provider money
        if obj.status == RefundPayout.Status.PENDING and obj.method == "bank_transfer":
            return "Refund not paid yet: pay it back by transfer, then mark it done"
        return obj.get_status_display()

    def get_customer_name(self, obj):
        return obj.customer.name if obj.customer_id else None


class RefundAuditEntrySerializer(serializers.ModelSerializer):
    event_label = serializers.CharField(source="get_event_display", read_only=True)

    class Meta:
        model = RefundAuditEntry
        fields = [
            "id", "event", "event_label", "kind", "document_number", "actor_email", "requested_by_email",
            "self_approved", "occurred_at", "old_status", "new_status", "amount", "refund_method",
            "reason_code", "reason_note", "provider_reference", "details",
        ]
        read_only_fields = fields


class InvoiceSerializer(serializers.ModelSerializer):
    delivery_vat_included = serializers.DecimalField(max_digits=15, decimal_places=4, read_only=True)
    delivery_follows_prices = serializers.BooleanField(read_only=True)
    items = SaleItemSerializer(many=True, read_only=True)
    payments = SalePaymentSerializer(many=True, read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True, allow_null=True)
    folder_name = serializers.CharField(source="folder.name", read_only=True, allow_null=True)
    location_name = serializers.CharField(source="location.name", read_only=True, allow_null=True)
    # Money given back and any request waiting for approval (prefetched by the list view)
    pending_refund_request = serializers.SerializerMethodField()
    refund_payouts = serializers.SerializerMethodField()
    refund_status = serializers.SerializerMethodField()
    # What returns took off the debt, so Total - Returns - Paid = Amount due adds up on screen
    returns_amount = serializers.SerializerMethodField()

    def get_returns_amount(self, obj):
        from . import balances
        cached = getattr(obj, "_prefetched_objects_cache", {}).get("returns")
        if cached is not None and len(cached) == 0:
            return "0.0000"  # no returns: no query per invoice in a list
        return f"{balances.returns_credit(obj):.4f}"

    def _open_requests(self, obj):
        cached = getattr(obj, "open_refund_requests", None)
        if cached is not None:
            return cached
        from django.utils import timezone
        return list(RefundRequest.objects.filter(
            invoice=obj, status=RefundRequest.Status.PENDING, expires_at__gt=timezone.now(),
        ).select_related("requested_by"))

    def _payouts(self, obj):
        cached = getattr(obj, "_prefetched_objects_cache", {}).get("refund_payouts")
        return list(cached) if cached is not None else list(obj.refund_payouts.all())

    def get_pending_refund_request(self, obj):
        reqs = self._open_requests(obj)
        return RefundRequestSerializer(reqs[0]).data if reqs else None

    def get_refund_payouts(self, obj):
        return RefundPayoutSerializer(self._payouts(obj), many=True).data

    def get_refund_status(self, obj):
        statuses = {p.status for p in self._payouts(obj)}
        if RefundPayout.Status.FAILED in statuses:
            return "failed"
        if RefundPayout.Status.PENDING in statuses:
            return "pending_provider"
        if statuses:
            return "refunded"
        return "none"

    class Meta:
        model = Invoice
        fields = [
            "id", "invoice_number", "folder", "folder_name", "customer", "customer_name",
            "status", "payment_method", "issue_date", "due_date", "warehouse",
            "location", "location_name",
            "subtotal", "discount_amount", "tax_amount", "shipping_amount", "shipping_tax_amount",
            "delivery_vat_applied", "adjustment_amount", "total_amount",
            "delivery_charge", "delivery_vat_included", "delivery_follows_prices",
            "credit_applied", "amount_paid", "amount_due", "notes", "sold_by",
            "is_deferred", "fulfilled_at",
            "items", "payments", "created_at",
            "pending_refund_request", "refund_payouts", "refund_status", "returns_amount",
            # ── FIRS e-invoicing fields ───────────────────────────────────────────
            # All fields are read-only from the API consumer's perspective;
            # they are written only by EInvoicingService / webhook callbacks.
            "firs_status", "firs_irn", "firs_invoice_number", "firs_csid", "firs_qr_code",
        ]
        read_only_fields = [
            "id", "invoice_number", "subtotal", "discount_amount",
            "tax_amount", "shipping_amount", "shipping_tax_amount", "delivery_vat_applied", "adjustment_amount", "total_amount", "delivery_charge", "credit_applied", "amount_paid", "amount_due", "created_at",
            "is_deferred", "fulfilled_at",
            "firs_status", "firs_irn", "firs_invoice_number", "firs_csid", "firs_qr_code",
        ]


class CreateSaleSerializer(serializers.Serializer):
    """Input serializer for creating a new sale."""

    class ItemInputSerializer(serializers.Serializer):
        product_id = serializers.UUIDField()
        quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
        unit_price = serializers.DecimalField(
            max_digits=15, decimal_places=4, required=False, min_value=Decimal("0"),
        )
        discount_percent = serializers.DecimalField(
            max_digits=5, decimal_places=2, default=0, min_value=Decimal("0"), max_value=Decimal("100")
        )
        batch_id = serializers.UUIDField(required=False, allow_null=True)
        # Per-line VAT override: pick a configured TaxClass, or set an explicit
        # rate directly. Omit both to keep using the product's own default tax
        # class — see SaleService._process_line_item for the resolution order.
        tax_class_id = serializers.UUIDField(required=False, allow_null=True)
        tax_rate = serializers.DecimalField(
            max_digits=5, decimal_places=2, required=False, allow_null=True,
            min_value=Decimal("0"), max_value=Decimal("100"),
        )
        # Chosen modifier options (Size, Extras…). Priced and validated
        # server-side by ModifierService — the till sends only the IDs. Was
        # undeclared, so DRF dropped it and a "Large" sold at the base price.
        modifiers = serializers.ListField(
            child=serializers.UUIDField(), required=False, allow_empty=True, max_length=50,
        )

    customer_id = serializers.UUIDField(required=False, allow_null=True)
    warehouse_id = serializers.UUIDField()
    location_id = serializers.UUIDField(required=False, allow_null=True)
    payment_method = serializers.ChoiceField(choices=Invoice.PaymentMethod.choices)
    # Cap line items to 200 — prevents absurdly large payloads
    items = ItemInputSerializer(many=True, min_length=1, max_length=200)
    # max_length guards against oversized text being stored in the DB
    notes = serializers.CharField(required=False, default="", allow_blank=True, max_length=2000)
    sold_by = serializers.CharField(required=False, allow_blank=True, max_length=200)
    issue_date = serializers.DateField(required=False)
    due_date = serializers.DateField(required=False, allow_null=True)
    is_proforma = serializers.BooleanField(required=False, default=False)
    defer_fulfillment = serializers.BooleanField(required=False, default=False, write_only=True)
    shipping_amount = serializers.DecimalField(
        max_digits=15, decimal_places=4, required=False, default=Decimal("0"), min_value=Decimal("0")
    )
    # The delivery charge as quoted, priced like the goods. When sent it replaces shipping_amount.
    delivery_charge = serializers.DecimalField(
        max_digits=15, decimal_places=4, required=False, allow_null=True, min_value=Decimal("0")
    )

    def validate(self, attrs):
        issue_date = attrs.get('issue_date')
        due_date = attrs.get('due_date')
        if issue_date and due_date and due_date < issue_date:
            raise serializers.ValidationError(
                {"due_date": "Due date cannot be before the issue date."}
            )
        return attrs
    # Signed whole-invoice adjustment: negative = discount, positive = surcharge.
    # Spread across the lines BEFORE VAT (so VAT moves with it).
    adjustment_amount = serializers.DecimalField(
        max_digits=15, decimal_places=4, required=False, default=Decimal("0"),
    )
    amount_paid = serializers.DecimalField(max_digits=15, decimal_places=4, required=False, default=Decimal("0"), min_value=Decimal("0"))
    amount_tendered = serializers.DecimalField(max_digits=15, decimal_places=4, required=False, allow_null=True)
    credit_applied = serializers.DecimalField(max_digits=15, decimal_places=4, required=False, default=Decimal("0"), min_value=Decimal("0"))
    wht_rate_id = serializers.UUIDField(required=False, allow_null=True)
    # Tax the customer withheld from the money paid at the till (base excludes VAT). Optional:
    # without wht_amount, the system's own figure at the chosen rate is used.
    wht_rate_percent = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, allow_null=True, min_value=Decimal("0"), max_value=Decimal("100"))
    wht_amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True, min_value=Decimal("0"))
    wht_certificate_reference = serializers.CharField(required=False, default="", allow_blank=True, max_length=100)
    wht_payer_tin = serializers.CharField(required=False, default="", allow_blank=True, max_length=50)
    # Kind of payment from the withholding tax rate schedule, and how WE are paid (the column used).
    wht_payment_type = serializers.CharField(required=False, default="", allow_blank=True, max_length=30)
    wht_payee_type = serializers.ChoiceField(choices=["company", "individual"], required=False, default="company")
    # A manager or above may deliberately record a walk-in sale as unpaid
    # (an integration that invoices first); everyone else must be paid in full.
    allow_unpaid_walk_in = serializers.BooleanField(required=False, default=False, write_only=True)


class RecordPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=15, decimal_places=4, min_value=Decimal("0.01"))
    method = serializers.ChoiceField(choices=SalePayment.Method.choices)
    reference = serializers.CharField(required=False, default="", max_length=200)
    notes = serializers.CharField(required=False, default="", max_length=1000)
    cheque_number = serializers.CharField(required=False, default="", allow_blank=True, max_length=40)
    # Tax the customer withheld from this payment (all optional; the base excludes VAT).
    wht_rate_id = serializers.UUIDField(required=False, allow_null=True)
    wht_rate_percent = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, allow_null=True, min_value=Decimal("0"), max_value=Decimal("100"))
    wht_amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True, min_value=Decimal("0"))
    wht_certificate_reference = serializers.CharField(required=False, default="", allow_blank=True, max_length=100)
    wht_certificate_date = serializers.DateField(required=False, allow_null=True)
    wht_payer_tin = serializers.CharField(required=False, default="", allow_blank=True, max_length=50)
    # Kind of payment from the withholding tax rate schedule, and how WE are paid (the column used).
    wht_payment_type = serializers.CharField(required=False, default="", allow_blank=True, max_length=30)
    wht_payee_type = serializers.ChoiceField(choices=["company", "individual"], required=False, default="company")

    def wht_spec(self):
        from .withholding import make_spec
        d = self.validated_data
        return make_spec(
            wht_rate_id=d.get("wht_rate_id"), rate_percent=d.get("wht_rate_percent"),
            amount=d.get("wht_amount"), certificate_reference=d.get("wht_certificate_reference", ""),
            certificate_date=d.get("wht_certificate_date"), payer_tin=d.get("wht_payer_tin", ""),
            payment_type=d.get("wht_payment_type") or None,
            # the payee column only matters with a payment type; alone it is not a withholding
            payee_type=d.get("wht_payee_type"))


class SaleReturnItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_sku = serializers.CharField(source="product.sku", read_only=True)

    class Meta:
        model = SaleReturnItem
        fields = ["id", "original_item", "product", "product_name", "product_sku",
                  "quantity_returned", "unit_price", "refund_amount"]
        read_only_fields = ["id"]


class SaleReturnSerializer(serializers.ModelSerializer):
    items = SaleReturnItemSerializer(many=True, read_only=True)
    invoice_number = serializers.CharField(source="invoice.invoice_number", read_only=True)
    # Nullable — an invoice raised with no customer selected (walk-in/cash sale)
    # has invoice.customer = None, so this must default rather than 500.
    customer_name = serializers.CharField(source="invoice.customer.name", read_only=True, default=None)
    processed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SaleReturn
        fields = [
            "id", "return_number", "invoice", "invoice_number", "customer_name", "reason",
            "notes", "return_date", "total_refund", "restocked",
            "delivery_refund_amount", "delivery_tax_refund",
            "processed_by", "processed_by_name", "items", "created_at",
        ]
        read_only_fields = ["id", "return_number", "total_refund", "delivery_refund_amount",
                            "delivery_tax_refund", "created_at"]

    def get_processed_by_name(self, obj):
        if not obj.processed_by_id:
            return None
        name = f"{obj.processed_by.first_name} {obj.processed_by.last_name}".strip()
        return name or obj.processed_by.email


class ProcessReturnSerializer(serializers.Serializer):
    """Input for processing a sales return."""

    class ReturnItemSerializer(serializers.Serializer):
        sale_item_id = serializers.UUIDField()
        quantity_returned = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))

    invoice_id = serializers.UUIDField(required=False, allow_null=True)  # ignored — taken from URL
    items = ReturnItemSerializer(many=True, min_length=1, max_length=200)
    reason = serializers.ChoiceField(choices=SaleReturn.Reason.choices, default=SaleReturn.Reason.OTHER)
    notes = serializers.CharField(required=False, default="", allow_blank=True, max_length=2000)
    restocked = serializers.BooleanField(default=True)
    return_date = serializers.DateField(required=False)
    # How the customer is refunded; omitted = the way the invoice was paid.
    refund_method = serializers.ChoiceField(choices=["cash", "bank", "account", "store_credit"], required=False, allow_null=True)
    # "Refund the delivery charge too?": gives back the delivery charge and the VAT on it as well.
    # Off by default: a return of goods keeps the delivery charge (and its VAT) in the books.
    refund_delivery = serializers.BooleanField(required=False, default=False)


class RecurringInvoiceSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True, allow_null=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)

    class Meta:
        model = RecurringInvoice
        fields = [
            'id', 'template_name', 'customer', 'customer_name', 'custom_customer_name',
            'warehouse', 'warehouse_name',
            'frequency', 'interval', 'next_run_date', 'end_date', 'max_occurrences',
            'occurrences_count', 'is_active', 'items', 'notes', 'payment_method', 'created_at',
        ]
        read_only_fields = ['id', 'occurrences_count', 'created_at']
