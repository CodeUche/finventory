from decimal import Decimal

from rest_framework import serializers

from apps.core.validators import validate_file_upload

from .models import PurchaseOrder, PurchaseOrderItem


def price_line(attrs, tax_rate):
    """Fill discount, VAT and total on one order line at `tax_rate`. A product
    marked tax-inclusive means unit_cost already contains the tax."""
    gross = attrs["quantity_ordered"] * attrs["unit_cost"]
    discount_pct = attrs.get("discount_percent") or Decimal("0")
    discount_amount = (gross * discount_pct / Decimal("100")).quantize(Decimal("0.01"))
    after_discount = gross - discount_amount
    product = attrs.get("product")
    if product is not None and product.tax_type == product.TaxType.INCLUSIVE and tax_rate > 0:
        tax_amount = (after_discount * tax_rate / (Decimal("100") + tax_rate)).quantize(Decimal("0.01"))
        line_total = after_discount
    else:
        tax_amount = (after_discount * tax_rate / Decimal("100")).quantize(Decimal("0.01"))
        line_total = after_discount + tax_amount
    attrs["discount_amount"] = discount_amount
    attrs["tax_rate"] = tax_rate
    attrs["tax_amount"] = tax_amount
    attrs["line_total"] = line_total


class PurchaseOrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    is_fully_received = serializers.BooleanField(read_only=True)

    class Meta:
        model = PurchaseOrderItem
        fields = [
            "id", "product", "product_name",
            "quantity_ordered", "quantity_received",
            "unit_cost", "discount_percent", "discount_amount",
            "tax_rate", "tax_amount", "line_total",
            "batch_number", "expiry_date", "is_fully_received",
        ]
        read_only_fields = ["id", "quantity_received", "discount_amount", "tax_rate", "tax_amount", "line_total"]

    def validate(self, attrs):
        # Same VAT rule as sales (SaleService.default_tax_rate). The order's
        # supplier is not known here; PurchaseOrderSerializer.validate zeroes
        # the VAT when the supplier is known not to be VAT registered.
        product = attrs.get("product")
        rate = Decimal("0")
        if product is not None:
            from apps.sales.services import SaleService
            rate = SaleService.default_tax_rate(product)
        price_line(attrs, rate)
        return attrs


class PurchaseOrderSerializer(serializers.ModelSerializer):
    items = PurchaseOrderItemSerializer(many=True, required=False)
    supplier_name = serializers.SerializerMethodField()

    def get_supplier_name(self, obj):
        return obj.supplier.name if obj.supplier_id else "Walk-in / No Supplier"
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    # The Bill this PO produced, however it got there — auto-created on
    # receipt (_upsert_bill_for_po) or explicit convert_to_bill. Surfaces the
    # PO↔Bill link the reviewer asked for without a second round-trip.
    bill_id = serializers.SerializerMethodField()
    bill_number = serializers.SerializerMethodField()
    # Goods received but not yet invoiced by the supplier (net value, no VAT).
    value_not_invoiced = serializers.SerializerMethodField()

    def get_value_not_invoiced(self, obj):
        v = obj.grni_outstanding
        return str(v if v > 0 else 0)

    def get_bill_id(self, obj):
        bill = obj.bills_from_po.first()
        return str(bill.id) if bill else None

    def get_bill_number(self, obj):
        bill = obj.bills_from_po.first()
        return bill.bill_number if bill else None

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "po_number", "supplier", "supplier_name",
            "warehouse", "warehouse_name", "status", "order_date", "expected_date",
            "received_date", "subtotal", "discount_amount", "tax_amount", "delivery_amount", "total_amount",
            "delivery_type", "delivery_notes", "notes", "receipt", "items", "created_at",
            "billed_before_receipt", "bill_id", "bill_number",
            "grni_value_received", "grni_value_billed", "value_not_invoiced", "first_receipt_date",
        ]
        read_only_fields = ["id", "po_number", "subtotal", "discount_amount", "tax_amount", "total_amount", "created_at", "billed_before_receipt",
                            "grni_value_received", "grni_value_billed", "first_receipt_date"]
        extra_kwargs = {
            "notes": {"max_length": 2000, "required": False, "allow_blank": True},
            "supplier": {"required": False, "allow_null": True},
            # Allow only PDF/image receipts; file size capped by validate_file_upload
            "receipt": {"validators": [validate_file_upload], "required": False},
        }

    def validate(self, attrs):
        # A supplier who is not VAT registered cannot charge VAT, so the order
        # carries none (input VAT is only valid from a registered supplier; see
        # apps.tax.input_vat). "Unknown" keeps the normal rule.
        supplier = attrs.get("supplier")
        if supplier is not None and supplier.vat_registered == "no":
            for item in attrs.get("items") or []:
                price_line(item, Decimal("0"))
        return attrs

    def create(self, validated_data):
        items_data = validated_data.pop("items", [])
        gross_subtotal = sum(
            (item["quantity_ordered"] * item["unit_cost"] for item in items_data), Decimal("0")
        )
        discount_total = sum((item.get("discount_amount") or Decimal("0")) for item in items_data) if items_data else Decimal("0")
        tax_total = sum((item.get("tax_amount") or Decimal("0")) for item in items_data) if items_data else Decimal("0")
        delivery_amount = validated_data.get("delivery_amount") or Decimal("0")

        validated_data["subtotal"] = gross_subtotal
        validated_data["discount_amount"] = discount_total
        validated_data["tax_amount"] = tax_total
        validated_data["delivery_amount"] = delivery_amount
        validated_data["total_amount"] = gross_subtotal - discount_total + tax_total + delivery_amount
        po = PurchaseOrder.objects.create(**validated_data)
        for item_data in items_data:
            PurchaseOrderItem.objects.create(
                purchase_order=po,
                organisation=po.organisation,
                **item_data,
            )
        return po


class ReceiveItemSerializer(serializers.Serializer):
    item_id = serializers.UUIDField()
    quantity_received = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    # Batch numbers are short reference codes — cap to prevent oversized strings
    batch_number = serializers.CharField(required=False, default="", max_length=100)
    expiry_date = serializers.DateField(required=False, allow_null=True)


class SupplierInvoiceLineSerializer(serializers.Serializer):
    """One line of the supplier's invoice for goods already received."""
    po_item_id = serializers.UUIDField()
    quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    # The price on the supplier's invoice (before VAT). Leave out to use the order price.
    unit_cost = serializers.DecimalField(max_digits=15, decimal_places=4, required=False, min_value=Decimal("0.0001"))
    vat_amount = serializers.DecimalField(max_digits=15, decimal_places=2, required=False, min_value=Decimal("0"))
    vat_claimable = serializers.BooleanField(required=False, allow_null=True)
    vat_reason = serializers.ChoiceField(
        choices=["", "private_use", "entertainment", "motor_vehicle", "exempt", "no_valid_invoice", "no_vat", "other"],
        required=False, allow_blank=True)
    vat_excess_reason = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def validate(self, attrs):
        if attrs.get("vat_claimable") is False and not attrs.get("vat_reason"):
            raise serializers.ValidationError({"vat_reason": "Choose why this VAT cannot be claimed back."})
        return attrs


class SupplierInvoiceSerializer(serializers.Serializer):
    issue_date = serializers.DateField()
    due_date = serializers.DateField()
    # The supplier's own invoice number. Needed for the input VAT to count when the supplier's VAT status is not known.
    reference = serializers.CharField(required=False, allow_blank=True, default="", max_length=100)
    notes = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)
    lines = SupplierInvoiceLineSerializer(many=True, min_length=1, max_length=200)


from .models import PurchaseReturn, PurchaseReturnItem  # noqa: E402


class PurchaseReturnItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_sku = serializers.CharField(source="product.sku", read_only=True)

    class Meta:
        model = PurchaseReturnItem
        fields = ["id", "product", "product_name", "product_sku",
                  "quantity_returned", "unit_cost", "line_total"]
        read_only_fields = fields


class PurchaseReturnSerializer(serializers.ModelSerializer):
    items = PurchaseReturnItemSerializer(many=True, read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, default=None)
    po_number = serializers.CharField(source="purchase_order.po_number", read_only=True)

    class Meta:
        model = PurchaseReturn
        fields = ["id", "return_number", "purchase_order", "po_number", "supplier",
                  "supplier_name", "warehouse", "return_date", "reason", "refund_method",
                  "subtotal", "tax_amount", "total_amount", "gl_post_status", "items", "created_at"]
        read_only_fields = fields
