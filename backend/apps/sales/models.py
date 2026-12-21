"""
Sales models: Invoice, SaleItem, Payment.

Architecture:
    - Invoice is the central document. Each invoice has line items (SaleItem).
    - Payments are linked to invoices (partial payments supported).
    - Payment method tracking enables cash-flow analysis.
    - Tax amounts are stored denormalised for historical accuracy
      (tax rates can change; stored amounts reflect the rate at time of sale).
"""

from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.models import MoneyField, TenantAwareModel
from apps.core.utils import generate_reference


class Location(TenantAwareModel):
    """
    A sales location / branch / store where transactions happen.

    Distinct from Warehouse (storage only). Locations are where sales are
    recorded — e.g. Main Branch, Victoria Island Showroom, Online Store.
    """

    name = models.CharField(max_length=200)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="managed_locations",
    )
    is_active = models.BooleanField(default=True)

    class Meta(TenantAwareModel.Meta):
        unique_together = [["organisation", "name"]]

    def __str__(self):
        return self.name


class InvoiceFolder(TenantAwareModel):
    """
    A named folder for organising sales invoices.
    Supports unlimited nesting for hierarchical organisation.
    Example: "2026" → "Q1" → "January Sales"
    """
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    folder_date = models.DateField(null=True, blank=True)
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.CASCADE, related_name='children'
    )

    class Meta(TenantAwareModel.Meta):
        ordering = ['-folder_date', 'name']

    def __str__(self):
        return self.name

    def get_ancestors(self):
        ancestors = []
        current = self.parent
        while current:
            ancestors.insert(0, {'id': str(current.id), 'name': current.name})
            current = current.parent
        return ancestors


class Invoice(TenantAwareModel):
    """
    Sales invoice / POS receipt.

    A single invoice can have multiple line items, partial payments,
    and different payment methods.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PROFORMA = "proforma", "Proforma"   # Estimate / pro-forma invoice
        CONFIRMED = "confirmed", "Confirmed"
        PAID = "paid", "Paid"
        PARTIALLY_PAID = "partially_paid", "Partially Paid"
        OVERDUE = "overdue", "Overdue"
        VOIDED = "voided", "Voided"
        CREDIT = "credit", "Credit"   # Sold on credit
        RETURNED = "returned", "Returned"          # All items fully returned via credit note(s)

    class PaymentMethod(models.TextChoices):
        CASH = "cash", "Cash"
        BANK_TRANSFER = "bank_transfer", "Bank Transfer"
        POS = "pos", "POS Terminal"
        CHEQUE = "cheque", "Cheque"
        CREDIT = "credit", "Credit"
        MIXED = "mixed", "Mixed"

    invoice_number = models.CharField(max_length=50, unique=True, db_index=True)
    folder = models.ForeignKey(
        InvoiceFolder, null=True, blank=True, on_delete=models.SET_NULL, related_name='invoices'
    )
    customer = models.ForeignKey(
        "customers.Customer",
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name="invoices",
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    payment_method = models.CharField(
        max_length=20, choices=PaymentMethod.choices, default=PaymentMethod.CASH
    )
    issue_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    warehouse = models.ForeignKey(
        "inventory.Warehouse",
        on_delete=models.PROTECT,
        related_name="invoices",
    )
    location = models.ForeignKey(
        Location,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="invoices",
    )

    # Financials (all denormalised from line items for performance)
    subtotal = MoneyField()
    discount_amount = MoneyField()
    tax_amount = MoneyField()
    # Optional delivery/shipping charge — folded into total_amount and posted to the
    # Delivery Income account (the shipping_income_account mapping; plain revenue only
    # if an organisation has deliberately unmapped it).
    shipping_amount = MoneyField(default=0)
    # VAT charged on the delivery charge (follows the goods' rate — see
    # apps.sales.rules.DELIVERY_VAT_FOLLOWS_GOODS). Already inside tax_amount
    # and total_amount; kept separately so documents can show it.
    shipping_tax_amount = MoneyField(default=0)
    # The delivery charge as quoted, when it is priced like the goods: with VAT-inclusive prices it contains
    # its VAT and shipping_amount (always ex-VAT) is smaller. NULL = an invoice raised before this, or by a
    # caller that gave the ex-VAT figure: VAT is on top of shipping_amount.
    delivery_charge = MoneyField(null=True, blank=True, default=None)
    # Was this invoice raised under the "delivery VAT follows the goods" rule? Stamped once
    # when the invoice is created, from apps.sales.rules, and kept when it is edited, so an
    # invoice raised before the rule was on keeps its original treatment (an edit never
    # quietly adds VAT to it) and one raised under the rule keeps it even when every line
    # is zero-rated (where shipping_tax_amount alone cannot tell).
    delivery_vat_applied = models.BooleanField(default=False, db_default=False)

    @property
    def delivery_vat_included(self) -> Decimal:
        """The part of shipping_tax_amount that is inside delivery_charge."""
        if self.delivery_charge is None:
            return Decimal("0")
        return Decimal(str(self.delivery_charge)) - Decimal(str(self.shipping_amount or 0))

    @property
    def delivery_follows_prices(self) -> bool:
        """An edit prices the delivery like the goods: not for one raised with VAT on top of its charge."""
        return self.delivery_charge is not None or not self.shipping_amount
    # Signed whole-invoice adjustment (negative = discount, positive =
    # surcharge), spread across the lines before VAT. Already reflected in
    # every line_total and in total_amount.
    adjustment_amount = MoneyField(default=0)
    # WHT rate the customer deducts at, if any. WHT is recorded once per
    # payment received (not on the invoice total), so later payments need it.
    wht_rate_id = models.UUIDField(null=True, blank=True)
    # The VAT-timing rule in force when the invoice was raised ("invoice" or
    # "delivery"; see apps.sales.rules). Read at delivery / void / retry so
    # flipping the setting mid-flight cannot double-book or drop VAT. Null on
    # older invoices = follow the current setting.
    vat_timing = models.CharField(max_length=10, null=True, blank=True)
    total_amount = MoneyField()
    credit_applied = MoneyField(default=0)  # Store credit redeemed on this invoice
    amount_paid = MoneyField()
    amount_due = MoneyField()

    notes = models.TextField(blank=True)
    sold_by = models.CharField(max_length=200, blank=True, db_index=True)

    # ── FIRS e-invoicing fields ───────────────────────────────────────────────
    # All fields are nullable / blank so existing invoices are unaffected.
    # Populated only when the organisation has an active FirsConfig (is_enrolled=True).
    firs_status = models.CharField(
        max_length=30, default="not_enrolled", db_index=True,
        help_text="not_enrolled | pending | submitted | cleared | failed | bypassed",
    )
    firs_irn = models.CharField(
        max_length=200, blank=True,
        help_text="FIRS Invoice Reference Number — assigned after clearance.",
    )
    firs_invoice_number = models.CharField(
        max_length=200, blank=True,
        help_text="FIRS-assigned invoice number (different from internal invoice_number).",
    )
    firs_csid = models.CharField(
        max_length=500, blank=True,
        help_text="Cryptographic Stamp Identifier from DigiTax.",
    )
    firs_transaction_type = models.CharField(
        max_length=3, blank=True,
        help_text="B2B | B2G | B2C — resolved at submission time.",
    )
    firs_qr_code = models.TextField(
        blank=True,
        help_text="Base64-encoded QR code PNG for embedding in invoice PDF.",
    )
    tax_point_date = models.DateField(
        null=True, blank=True,
        help_text="Date VAT becomes legally due. Defaults to issue_date if not set.",
    )
    delivery_start = models.DateField(null=True, blank=True)
    delivery_end = models.DateField(null=True, blank=True)
    payment_terms_text = models.CharField(
        max_length=500, blank=True,
        help_text="Free-text payment terms sent to FIRS (e.g. 'Net 30').",
    )
    transmitted_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp when invoice was transmitted to FIRS for clearance.",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invoices",
    )

    # ── Deferred fulfillment ───────────────────────────────────────────────
    # A "manual" invoice can be billed/paid today while stock deduction +
    # GL posting are deferred until the goods/services are actually
    # fulfilled. Status (Invoice.Status) still reflects the customer-facing
    # billing state (confirmed/paid/credit etc.) as normal — these two
    # fields track fulfillment independently.
    is_deferred = models.BooleanField(
        default=False,
        help_text="True if stock deduction + GL posting were deferred at creation time.",
    )
    fulfilled_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When stock/GL were posted for a deferred invoice. Null = not yet fulfilled.",
    )

    # GL auto-post tracking
    GL_STATUS = [
        ('pending', 'Pending'), ('posted', 'Posted'),
        ('failed', 'Failed'), ('not_configured', 'Not Configured'),
    ]
    gl_post_status = models.CharField(max_length=20, choices=GL_STATUS, default='pending')
    gl_post_error  = models.TextField(blank=True, default='')

    class Meta(TenantAwareModel.Meta):
        indexes = [
            models.Index(fields=["organisation", "status", "issue_date"]),
            models.Index(fields=["customer", "status"]),
        ]

    def __str__(self):
        return self.invoice_number

    @classmethod
    def generate_number(cls, organisation):
        """
        Generate a sequential invoice number per organisation.

        Uses MAX(invoice_number) scan within the org to find the next sequence
        value, which is safe against concurrent cross-org requests (different
        org prefixes never collide because each org uses its own 4-char hex
        prefix derived from its UUID).
        """
        from django.db.models import Max
        # 4-char hex prefix from org UUID. Only 65,536 values exist, so two orgs CAN share one;
        # the sequence is still per org (see the filter below) and the unique constraint is the backstop.
        org_prefix = str(organisation.id).replace('-', '')[:4].upper()
        prefix = f"INV-{org_prefix}"
        # Use all_objects so voided/deleted invoices don't reset the counter
        last = cls.all_objects.filter(
            organisation=organisation,
            invoice_number__startswith=prefix,
        ).aggregate(last=Max('invoice_number'))['last']
        if last:
            try:
                seq = int(last.split('-')[-1]) + 1
            except (ValueError, IndexError):
                seq = cls.all_objects.filter(organisation=organisation).count() + 1
        else:
            seq = 1
        return f"{prefix}-{seq:06d}"


class SaleItem(TenantAwareModel):
    """One line on an invoice."""

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        "inventory.Product", on_delete=models.PROTECT, related_name="sale_items"
    )
    batch = models.ForeignKey(
        "inventory.Batch", null=True, blank=True, on_delete=models.SET_NULL
    )
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    quantity_returned = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text="Cumulative quantity returned so far for this line item"
    )
    unit_price = MoneyField()
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    discount_amount = MoneyField()
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax_amount = MoneyField()
    line_total = MoneyField(help_text="After discount and tax")
    adjustment_amount = MoneyField(
        default=0, help_text="This line's share of the whole-invoice +/- adjustment (before VAT)"
    )
    cost_of_goods = MoneyField(help_text="Cost at time of sale for COGS tracking")
    # This line's share of the invoice's delivery charge and the VAT on that share, split by
    # line value (apps.sales.delivery_vat). They add up to Invoice.shipping_amount /
    # shipping_tax_amount, and give the VAT worksheet, the e-invoice and a delivery refund the
    # exact per-rate figures. Zero on invoices raised before the delivery rule existed.
    delivery_share = MoneyField(default=0, db_default=0)
    delivery_tax = MoneyField(default=0, db_default=0)

    # Chosen modifier options, snapshotted at sale time — see POSOrderItem.
    modifiers = models.JSONField(default=list, blank=True)

    class Meta(TenantAwareModel.Meta):
        pass

    def __str__(self):
        return f"{self.product.sku} × {self.quantity}"


class SalePayment(TenantAwareModel):
    """A payment against an invoice (supports partial/installment payments)."""

    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        BANK_TRANSFER = "bank_transfer", "Bank Transfer"
        POS = "pos", "POS"
        CHEQUE = "cheque", "Cheque"
        CREDIT_APPLIED = "credit_applied", "Credit Applied"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    amount = MoneyField()
    method = models.CharField(max_length=20, choices=Method.choices)
    reference = models.CharField(max_length=100, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    # Nullable: a payment confirmed by a gateway webhook or a storefront order
    # has no signed-in user behind it. Staff-recorded payments always set it.
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name="received_payments",
    )
    # Which till shift took this money. Set when a payment is recorded while the
    # cashier has a session open, so the end-of-day count is an exact figure
    # rather than a guess from timestamps. Gateway and storefront payments have
    # no session — correctly, since they never touch the drawer.
    till_session = models.ForeignKey(
        "pos.TillSession", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="payments",
    )
    notes = models.TextField(blank=True)
    # True when this payment was folded into the invoice's own sale journal at
    # creation (DR Cash sits inside that entry). False for every later receipt,
    # which has its own journal. A void/refund needs to know which.
    in_sale_journal = models.BooleanField(default=False)

    # ── 0.4.3 cash handling (WP-D). All additive, with database defaults so old
    # code keeps inserting rows during a rolling deploy.
    class ChequeStatus(models.TextChoices):
        NONE = "", "Not a cheque"
        UNDEPOSITED = "undeposited", "Cheque not yet banked"
        DEPOSITED = "deposited", "Cheque banked"
        BOUNCED = "bounced", "Cheque bounced"

    # Money came through the payment gateway (card / hosted checkout): it sits in
    # Gateway Clearing until the provider's settlement reaches the bank.
    via_gateway = models.BooleanField(default=False, db_default=False)
    gateway_provider = models.CharField(max_length=40, blank=True, default="", db_default="")
    # Tax the customer withheld from this payment. `amount` is the gross applied to
    # the invoice; the cash that really arrived is amount - wht_amount.
    wht_amount = MoneyField(default=0, db_default=0)
    cheque_number = models.CharField(max_length=40, blank=True, default="", db_default="")
    cheque_status = models.CharField(
        max_length=12, blank=True, choices=ChequeStatus.choices, default="", db_default="")
    bank_deposit = models.ForeignKey(
        "sales.BankDeposit", null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    bounced_at = models.DateTimeField(null=True, blank=True)
    bounce_charge = MoneyField(default=0, db_default=0)

    class Meta(TenantAwareModel.Meta):
        pass

    def save(self, *args, **kwargs):
        # A cheque is not in the bank until somebody banks it, whichever path
        # recorded it (sale form, pay endpoint, split payment, online store).
        if self.method == "cheque" and not self.cheque_status and Decimal(str(self.amount or 0)) > 0:
            self.cheque_status = self.ChequeStatus.UNDEPOSITED
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = list(kwargs["update_fields"]) + ["cheque_status"]
        super().save(*args, **kwargs)

    @property
    def cash_received(self):
        return Decimal(str(self.amount or 0)) - Decimal(str(self.wht_amount or 0))


class RecurringInvoice(TenantAwareModel):
    DAILY = 'daily'; WEEKLY = 'weekly'; MONTHLY = 'monthly'; QUARTERLY = 'quarterly'; ANNUAL = 'annual'
    FREQ_CHOICES = [(f, f) for f in [DAILY, WEEKLY, MONTHLY, QUARTERLY, ANNUAL]]

    template_name = models.CharField(max_length=200)
    customer = models.ForeignKey('customers.Customer', null=True, blank=True, on_delete=models.SET_NULL)
    custom_customer_name = models.CharField(max_length=255, blank=True, help_text="Free-text customer/vendor name when not in the customer list")
    warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT)
    frequency = models.CharField(max_length=20, choices=FREQ_CHOICES, default=MONTHLY)
    interval = models.PositiveIntegerField(default=1)
    next_run_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    max_occurrences = models.PositiveIntegerField(null=True, blank=True)
    occurrences_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    items = models.JSONField(default=list)  # [{product_id, quantity, unit_price, discount_percent}]
    notes = models.TextField(blank=True)
    payment_method = models.CharField(max_length=30, default='credit')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='recurring_invoices')

    class Meta:
        ordering = ['next_run_date']

    def __str__(self):
        return self.template_name


class RecurringInvoiceLog(TenantAwareModel):
    SUCCESS = 'success'; FAILED = 'failed'
    STATUS_CHOICES = [(s, s) for s in [SUCCESS, FAILED]]

    recurring_invoice = models.ForeignKey(RecurringInvoice, on_delete=models.CASCADE, related_name='logs')
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.SET_NULL)
    generated_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ['-generated_at']


class SaleReturn(TenantAwareModel):
    """
    A credit note / sales return against an original invoice.

    Restocks inventory and creates a credit for the customer.
    """

    class Reason(models.TextChoices):
        DEFECTIVE = "defective", "Defective / Damaged"
        WRONG_ITEM = "wrong_item", "Wrong Item Delivered"
        CUSTOMER_CHANGE = "customer_change", "Customer Changed Mind"
        OVERCHARGE = "overcharge", "Overcharge / Price Error"
        OTHER = "other", "Other"

    return_number = models.CharField(max_length=50, unique=True)
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="returns")
    reason = models.CharField(max_length=30, choices=Reason.choices, default=Reason.OTHER)
    notes = models.TextField(blank=True)
    return_date = models.DateField()
    total_refund = MoneyField(default=0)
    restocked = models.BooleanField(default=True, help_text="Whether items were physically returned to stock")
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="processed_returns"
    )

    # How the customer was made whole, and how much of it went to store credit
    # (db_default: old code that does not know these columns keeps inserting).
    refund_method = models.CharField(max_length=20, blank=True, db_default="")
    store_credit_amount = MoneyField(default=0, db_default=0)
    # The delivery charge handed back with this return (the "Refund the delivery charge too?"
    # choice) and the VAT on it. Both already inside total_refund. Zero when the delivery is kept.
    delivery_refund_amount = MoneyField(default=0, db_default=0)
    delivery_tax_refund = MoneyField(default=0, db_default=0)

    class Meta(TenantAwareModel.Meta):
        ordering = ["-return_date"]

    def __str__(self):
        return self.return_number

    @classmethod
    def generate_number(cls, organisation):
        from django.db.models import Max
        org_prefix = str(organisation.id).replace('-', '')[:4].upper()
        prefix = f"RTN-{org_prefix}"
        last = cls.all_objects.filter(
            organisation=organisation, return_number__startswith=prefix
        ).aggregate(last=Max('return_number'))['last']
        if last:
            try:
                seq = int(last.split('-')[-1]) + 1
            except (ValueError, IndexError):
                seq = cls.all_objects.filter(organisation=organisation).count() + 1
        else:
            seq = 1
        return f"{prefix}-{seq:06d}"


class SaleReturnItem(TenantAwareModel):
    """One line item in a sales return / credit note."""

    sale_return = models.ForeignKey(SaleReturn, on_delete=models.CASCADE, related_name="items")
    original_item = models.ForeignKey(SaleItem, on_delete=models.PROTECT, related_name="return_items")
    product = models.ForeignKey("inventory.Product", on_delete=models.PROTECT)
    quantity_returned = models.DecimalField(max_digits=12, decimal_places=2)
    unit_price = MoneyField()
    refund_amount = MoneyField()          # VAT-inclusive refund to the customer
    tax_refund = MoneyField(default=0)    # VAT portion of refund_amount (reverses output VAT)

    class Meta(TenantAwareModel.Meta):
        pass

    def __str__(self):
        return f"{self.product.sku} × {self.quantity_returned} (return)"


# ── Void / refund approval (maker-checker) and refund tracking ─────────────────

VOID_REASONS = (
    ("customer_cancelled", "Customer cancelled"),
    ("wrong_item_or_price", "Wrong item or price"),
    ("duplicate_sale", "Duplicate sale"),
    ("out_of_stock", "Out of stock"),
    ("entered_by_mistake", "Entered by mistake"),
    ("fraud_or_dispute", "Fraud or dispute"),
    ("other", "Other"),
)


class RefundRequest(TenantAwareModel):
    """A request to give money back (void of a paid invoice, a deposit refund,
    or a cash-out of unused store credit) that a second person must approve.

    The row is also the decision record: once it leaves 'pending' it is not
    edited again. The step-by-step trail lives in RefundAuditEntry.
    """

    class Kind(models.TextChoices):
        VOID = "void", "Void"
        DEPOSIT_REFUND = "deposit_refund", "Deposit refund"
        CREDIT_CASH_OUT = "credit_cash_out", "Store credit cash-out"

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"

    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.CASCADE, related_name="refund_requests")
    customer = models.ForeignKey(
        "customers.Customer", null=True, blank=True, on_delete=models.CASCADE, related_name="refund_requests",
    )
    # the number people recognise (invoice number, or the customer's code), kept as written
    document_number = models.CharField(max_length=60, blank=True)
    amount = MoneyField(default=0, help_text="Money to give back, as known when asked.")
    refund_method = models.CharField(max_length=20, blank=True)
    reason_code = models.CharField(max_length=30)
    reason_note = models.TextField(blank=True)
    # what the action needs when it finally runs (deposit refund amount/method, ...)
    payload = models.JSONField(default=dict, blank=True)

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True)
    self_approved = models.BooleanField(default=False)
    expires_at = models.DateTimeField(db_index=True)

    class Meta(TenantAwareModel.Meta):
        ordering = ["-requested_at"]
        indexes = [models.Index(fields=["organisation", "status", "kind"])]
        constraints = [
            # one open request per invoice and kind: a double click cannot make two
            models.UniqueConstraint(
                fields=["invoice", "kind"],
                condition=models.Q(status="pending", invoice__isnull=False, is_deleted=False),
                name="uniq_open_refund_request_per_invoice_kind",
            ),
            # and one open store-credit cash-out per customer (the code checks too; this is the backstop)
            models.UniqueConstraint(
                fields=["customer"],
                condition=models.Q(kind="credit_cash_out", status="pending", customer__isnull=False, is_deleted=False),
                name="uniq_open_cash_out_per_customer",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} request {self.document_number} ({self.status})"


class RefundAuditEntry(TenantAwareModel):
    """Append-only trail of everything that happens to a refund request or payout:
    who asked, who approved, self-approved flag, times, reason, original document
    number, amounts, method, provider reference, old and new status.

    Rows can be added but never changed or deleted (save() of an existing row and
    delete() both refuse)."""

    class Event(models.TextChoices):
        REQUESTED = "requested", "Requested"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"
        EXECUTED = "executed", "Carried out"
        REFUND_PAID = "refund_paid", "Refund paid"
        REFUND_DONE = "refund_done", "Refund confirmed done"
        REFUND_FAILED = "refund_failed", "Refund failed"

    request = models.ForeignKey(RefundRequest, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit")
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    event = models.CharField(max_length=20, choices=Event.choices, db_index=True)
    kind = models.CharField(max_length=20, blank=True)
    document_number = models.CharField(max_length=60, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    actor_email = models.CharField(max_length=254, blank=True)
    requested_by_email = models.CharField(max_length=254, blank=True)
    self_approved = models.BooleanField(default=False)
    occurred_at = models.DateTimeField(auto_now_add=True)
    old_status = models.CharField(max_length=30, blank=True)
    new_status = models.CharField(max_length=30, blank=True)
    amount = MoneyField(default=0)
    refund_method = models.CharField(max_length=20, blank=True)
    reason_code = models.CharField(max_length=30, blank=True)
    reason_note = models.TextField(blank=True)
    provider_reference = models.CharField(max_length=100, blank=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta(TenantAwareModel.Meta):
        ordering = ["occurred_at", "created_at"]
        indexes = [models.Index(fields=["organisation", "invoice", "occurred_at"])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError("The refund audit trail cannot be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("The refund audit trail cannot be deleted.")

    def hard_delete(self):
        raise PermissionError("The refund audit trail cannot be deleted.")


class RefundPayout(TenantAwareModel):
    """Money we owe a customer back (it sits in 2060 Customer Refunds Payable) until it
    is actually paid out.

    cash            paid out of the till straight away: status 'paid'
    anything else   (card, bank transfer, online): we cannot see the provider move the
                    money, so it waits as 'pending' until a manager confirms with a
                    date and a provider reference ('Mark refund done'). 'failed' keeps
                    the liability and alerts the managers. 'Refunded' is never shown
                    for non-cash money before that confirmation.
    """

    class Status(models.TextChoices):
        PAID = "paid", "Paid"
        PENDING = "pending", "Refund pending at provider"
        REFUNDED = "refunded", "Refunded"
        FAILED = "failed", "Refund failed"

    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.CASCADE, related_name="refund_payouts")
    customer = models.ForeignKey(
        "customers.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="refund_payouts",
    )
    request = models.ForeignKey(RefundRequest, null=True, blank=True, on_delete=models.SET_NULL, related_name="payouts")
    payment = models.ForeignKey(
        "sales.SalePayment", null=True, blank=True, on_delete=models.SET_NULL, related_name="refund_payouts",
    )
    # the ORIGINAL payment whose money is going back: the refund is paid out of wherever that money sits now
    source_payment = models.ForeignKey(
        "sales.SalePayment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    document_number = models.CharField(max_length=60, blank=True)
    amount = MoneyField()
    method = models.CharField(max_length=20)
    status = models.CharField(max_length=10, choices=Status.choices, db_index=True)
    reason_code = models.CharField(max_length=30, blank=True)
    # what the 2060 liability for this row is (equals amount unless withholding tax
    # or an older posting means the books hold less than the payment row says)
    liability_amount = MoneyField(default=0)
    provider_reference = models.CharField(max_length=100, blank=True)
    done_on = models.DateField(null=True, blank=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    confirmed_at = models.DateTimeField(null=True, blank=True)
    failure_note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta(TenantAwareModel.Meta):
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organisation", "status"]),
            models.Index(fields=["organisation", "created_at"], name="refundpay_org_created_idx"),
        ]

    def __str__(self):
        return f"Refund {self.amount} {self.document_number} ({self.status})"

    @property
    def is_open(self):
        return self.status in (self.Status.PENDING, self.Status.FAILED)
# 0.4.3 cash-handling records (kept in their own file; imported here so Django finds them)
from .cash_models import BankDeposit, SaleWithholding  # noqa: E402,F401
