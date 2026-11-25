"""
Purchase Order models.

Workflow: DRAFT → SENT → RECEIVED (partial or full) → CLOSED

Receiving a PO triggers stock inward movements via InventoryService.
"""

from django.conf import settings
from django.db import models
from apps.core.models import MoneyField, TenantAwareModel


class PurchaseOrder(TenantAwareModel):
    """Header for a purchase order sent to a supplier."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent to Supplier"
        PARTIALLY_RECEIVED = "partially_received", "Partially Received"
        RECEIVED = "received", "Fully Received"
        CLOSED = "closed", "Closed"
        CANCELED = "canceled", "Canceled"

    class DeliveryType(models.TextChoices):
        SELF_COLLECTION = "self_collection", "Self Collection"
        HAULAGE = "haulage", "Haulage / Courier"
        OTHER = "other", "Other"

    po_number = models.CharField(max_length=50, unique=True, db_index=True)
    supplier = models.ForeignKey(
        "suppliers.Supplier", null=True, blank=True,
        on_delete=models.PROTECT, related_name="purchase_orders"
    )
    warehouse = models.ForeignKey(
        "inventory.Warehouse", on_delete=models.PROTECT, related_name="purchase_orders"
    )
    status = models.CharField(max_length=25, choices=Status.choices, default=Status.DRAFT)
    order_date = models.DateField()
    expected_date = models.DateField(null=True, blank=True)
    received_date = models.DateField(null=True, blank=True)
    subtotal = MoneyField()
    discount_amount = MoneyField(default=0)
    tax_amount = MoneyField()
    # Real monetary freight/shipping cost — distinct from delivery_type/delivery_notes
    # below, which only describe HOW goods are collected, not what it costs.
    delivery_amount = MoneyField(default=0)
    total_amount = MoneyField()
    delivery_type = models.CharField(
        max_length=20, choices=DeliveryType.choices,
        default=DeliveryType.SELF_COLLECTION, blank=True
    )
    delivery_notes = models.CharField(max_length=255, blank=True, help_text="Custom delivery instructions")
    notes = models.TextField(blank=True)
    receipt = models.FileField(upload_to="purchase_receipts/", null=True, blank=True)
    # Set when this PO was billed via the explicit "Convert to Bill" action
    # BEFORE any physical receipt — the supplier invoice arrived first. When
    # true, a later goods receipt on this PO must NOT bill the supplier again
    # (that money is already booked): it only moves the value from the
    # goods-in-transit clearing account into Inventory. See
    # PurchaseService.convert_to_bill / _upsert_bill_for_po.
    billed_before_receipt = models.BooleanField(default=False)
    # Goods Received Not Invoiced (GRNI). Each receipt posts DR Inventory / CR GRNI at net value, with
    # no VAT. The supplier's bill later clears it. Outstanding = received - billed.
    grni_value_received = MoneyField(default=0, db_default=0)
    grni_value_billed = MoneyField(default=0, db_default=0)
    first_receipt_date = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_orders"
    )

    class Meta(TenantAwareModel.Meta):
        indexes = [models.Index(fields=["organisation", "status", "order_date"])]

    def __str__(self):
        return self.po_number

    @property
    def grni_outstanding(self):
        """Value received but not yet invoiced by the supplier (net, no VAT)."""
        return (self.grni_value_received or 0) - (self.grni_value_billed or 0)

    @classmethod
    def generate_number(cls, organisation):
        """
        Generate a collision-safe PO number using org-specific prefix + MAX().

        Format: PO-XXXX-000001  (XXXX = first 4 hex chars of org UUID)
        Uses MAX() on existing numbers (not count) so deletions/voids never
        cause duplicate key errors.
        """
        from django.db.models import Max
        import re

        prefix = str(organisation.id).replace("-", "")[:4].upper()
        pattern = f"PO-{prefix}-"

        last = (
            cls.objects.filter(po_number__startswith=pattern)
            .aggregate(m=Max("po_number"))["m"]
        )
        if last:
            m = re.search(r"-(\d+)$", last)
            next_seq = (int(m.group(1)) + 1) if m else 1
        else:
            next_seq = 1

        candidate = f"{pattern}{next_seq:06d}"
        # Safety: if somehow a collision still exists, keep incrementing
        while cls.objects.filter(po_number=candidate).exists():
            next_seq += 1
            candidate = f"{pattern}{next_seq:06d}"
        return candidate


class PurchaseOrderItem(TenantAwareModel):
    """A single line item on a purchase order."""

    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.CASCADE, related_name="items"
    )
    product = models.ForeignKey(
        "inventory.Product", on_delete=models.PROTECT, related_name="po_items"
    )
    quantity_ordered = models.DecimalField(max_digits=12, decimal_places=2)
    quantity_received = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # How much of the received quantity the supplier has invoiced (bill lines that clear GRNI).
    quantity_billed = models.DecimalField(max_digits=12, decimal_places=2, default=0, db_default=0)
    unit_cost = MoneyField()
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    discount_amount = MoneyField(default=0)
    # Input VAT — auto-computed from the product's tax class, the same rule
    # SaleService._process_line_item uses for sales, so a product's VAT
    # treatment is consistent whether it's being sold or purchased.
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax_amount = MoneyField(default=0)
    # quantity_ordered × unit_cost, net of discount, plus tax — the full line value.
    line_total = MoneyField()
    batch_number = models.CharField(max_length=100, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    class Meta(TenantAwareModel.Meta):
        pass

    def __str__(self):
        return f"{self.product.sku} × {self.quantity_ordered}"

    @property
    def quantity_not_invoiced(self):
        """Received but not yet on a supplier bill."""
        return max(self.quantity_received - self.quantity_billed, 0)

    @property
    def is_fully_received(self) -> bool:
        return self.quantity_received >= self.quantity_ordered


class PurchaseReturn(TenantAwareModel):
    """A return of received goods to a supplier (supplier debit note).

    Reduces inventory and posts a reversing journal: DR Accounts Payable (or Cash/Bank
    if refunded), CR Inventory (net cost), CR VAT Input (recoverable VAT reversed).
    """

    class RefundMethod(models.TextChoices):
        AP = "ap", "Reduce Payable (debit note)"
        CASH = "cash", "Cash Refund"
        BANK = "bank", "Bank Refund"

    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, related_name="returns"
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier", null=True, blank=True,
        on_delete=models.PROTECT, related_name="purchase_returns"
    )
    warehouse = models.ForeignKey(
        "inventory.Warehouse", on_delete=models.PROTECT, related_name="purchase_returns"
    )
    return_number = models.CharField(max_length=50, unique=True, db_index=True)
    return_date = models.DateField()
    reason = models.TextField(blank=True)
    refund_method = models.CharField(
        max_length=10, choices=RefundMethod.choices, default=RefundMethod.AP
    )
    subtotal = MoneyField(default=0)
    tax_amount = MoneyField(default=0)
    total_amount = MoneyField(default=0)
    gl_post_status = models.CharField(max_length=20, default="pending")
    gl_post_error = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_returns"
    )

    class Meta(TenantAwareModel.Meta):
        ordering = ["-return_date", "-created_at"]

    def __str__(self):
        return self.return_number

    @classmethod
    def generate_number(cls, organisation):
        from django.db.models import Max
        import re
        prefix = str(organisation.id).replace("-", "")[:4].upper()
        pattern = f"PRET-{prefix}-"
        last = cls.objects.filter(return_number__startswith=pattern).aggregate(m=Max("return_number"))["m"]
        seq = 1
        if last:
            m = re.search(r"-(\d+)$", last)
            seq = (int(m.group(1)) + 1) if m else 1
        candidate = f"{pattern}{seq:06d}"
        while cls.objects.filter(return_number=candidate).exists():
            seq += 1
            candidate = f"{pattern}{seq:06d}"
        return candidate


class PurchaseReturnItem(TenantAwareModel):
    """A single returned line."""

    purchase_return = models.ForeignKey(
        PurchaseReturn, on_delete=models.CASCADE, related_name="items"
    )
    po_item = models.ForeignKey(
        PurchaseOrderItem, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="return_items"
    )
    product = models.ForeignKey(
        "inventory.Product", on_delete=models.PROTECT, related_name="purchase_return_items"
    )
    quantity_returned = models.DecimalField(max_digits=12, decimal_places=2)
    unit_cost = MoneyField()
    line_total = MoneyField()

    class Meta(TenantAwareModel.Meta):
        pass

    def __str__(self):
        return f"{self.product.sku} × {self.quantity_returned} (return)"
