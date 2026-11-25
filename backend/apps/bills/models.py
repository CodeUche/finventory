from django.db import models
from apps.core.models import TenantAwareModel, MoneyField
from apps.suppliers.models import Supplier
from apps.authentication.models import User


class BillFolder(TenantAwareModel):
    """
    A named folder/group for organising bills.
    Supports unlimited nesting (parent → children) for hierarchical organisation.
    Example: "2026 Q1" → "January" → individual bills
    """
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    folder_date = models.DateField(null=True, blank=True, help_text="Date for this folder (optional)")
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


class Bill(TenantAwareModel):
    DRAFT = 'draft'; RECEIVED = 'received'; APPROVED = 'approved'
    PAID = 'paid'; PARTIALLY_PAID = 'partially_paid'; OVERDUE = 'overdue'; VOIDED = 'voided'
    STATUS_CHOICES = [(s, s) for s in [DRAFT, RECEIVED, APPROVED, PAID, PARTIALLY_PAID, OVERDUE, VOIDED]]

    bill_number = models.CharField(max_length=20, editable=False)
    folder = models.ForeignKey(
        BillFolder, null=True, blank=True, on_delete=models.SET_NULL, related_name='bills'
    )
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name='bills')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DRAFT)
    issue_date = models.DateField()
    due_date = models.DateField()
    reference = models.CharField(max_length=100, blank=True)
    # Real linkage to the PO this bill was auto-created from on receipt — the
    # `reference` field above is a free-text string a user can overwrite, so it's
    # not a reliable way to answer "which bills came from which PO" programmatically.
    source_purchase_order = models.ForeignKey(
        'purchases.PurchaseOrder', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='bills_from_po',
    )
    subtotal = MoneyField(default=0)
    tax_amount = MoneyField(default=0)
    # How the VAT on this bill is treated for the VAT worksheet. Only 'exempt'
    # changes anything: input VAT on exempt supplies cannot be claimed back.
    # Default 'standard' keeps every existing bill exactly as it was.
    VAT_TREATMENT_CHOICES = [
        ('standard', 'Standard rate'), ('zero_rated', 'Zero-rated'), ('exempt', 'Exempt'),
    ]
    vat_treatment = models.CharField(max_length=12, choices=VAT_TREATMENT_CHOICES, default='standard', db_default='standard')
    # Set by the user when VAT on this bill cannot be claimed back. Blank = claimable
    # (subject to the other rules). Any value excludes the bill's VAT from input VAT.
    NOT_CLAIMABLE_CHOICES = [
        ('private_use', 'Private or non-business use'),
        ('entertainment', 'Entertainment and hospitality'),
        ('motor_vehicle', 'Passenger motor vehicles'),
        ('other', 'Other'),
    ]
    vat_not_claimable_reason = models.CharField(max_length=20, choices=NOT_CLAIMABLE_CHOICES, blank=True, default='', db_default='')
    # True once the bill journal has posted with a per-line VAT split (claimable VAT to Input VAT,
    # the rest added to each line's cost). The VAT worksheet then reads what was BOOKED, so it and
    # the ledger always agree (see apps/tax/input_vat.py).
    vat_split_booked = models.BooleanField(default=False, db_default=False)
    total_amount = MoneyField(default=0)
    amount_paid = MoneyField(default=0)
    amount_due = MoneyField(default=0)
    notes = models.TextField(blank=True)
    attachment = models.FileField(upload_to='bill_attachments/', null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bills_created')
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='bills_approved')

    # GL auto-post tracking
    GL_STATUS = [
        ('pending', 'Pending'), ('posted', 'Posted'),
        ('failed', 'Failed'), ('not_configured', 'Not Configured'),
    ]
    gl_post_status = models.CharField(max_length=20, choices=GL_STATUS, default='pending')
    gl_post_error  = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        # Live rows only. Deletion is soft, so a plain unique_together kept the
        # deleted row in play and a bill number could never be entered again —
        # including after deleting one that was keyed in wrong.
        constraints = [
            models.UniqueConstraint(
                fields=['organisation', 'bill_number'],
                condition=models.Q(is_deleted=False),
                name='uniq_bill_org_bill_number',
            ),
        ]

    def __str__(self):
        return f"{self.bill_number}"

    def save(self, *args, **kwargs):
        if not self.bill_number:
            count = Bill.objects.filter(organisation=self.organisation).count()
            self.bill_number = f"BILL-{count + 1:04d}"
        super().save(*args, **kwargs)


class BillItem(TenantAwareModel):
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name='items')
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=15, decimal_places=4, default=1)
    unit_cost = MoneyField()
    line_total = MoneyField(default=0)
    expense_category = models.ForeignKey(
        'expenses.ExpenseCategory', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='bill_items'
    )
    account = models.ForeignKey(
        'accounting.Account', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='bill_items'
    )
    # Capitalisation: when set, this line's VAT-exclusive cost is debited to Fixed
    # Assets (1500) instead of an expense account, and a FixedAsset register record is
    # created on bill approval (Phase 1 — bill-line capitalisation).
    # Optional link to a catalogue product. A line for a stock-tracked (physical)
    # product goes to Inventory and receives the stock when the bill is booked;
    # lines without one (or for services) stay expensed.
    product = models.ForeignKey(
        'inventory.Product', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='bill_items',
    )
    capitalise = models.BooleanField(default=False)
    asset_category = models.CharField(max_length=20, blank=True, default='')
    useful_life_years = models.PositiveIntegerField(null=True, blank=True)
    # Input VAT on this line. 0 on older bills, where the bill's single VAT figure is spread over the
    # lines instead (apps/tax/input_vat.py line_vat_amounts).
    vat_amount = MoneyField(default=0, db_default=0)
    # "VAT claimable?" chosen by the person: None = let Audity decide (supplier VAT status and the
    # other rules), False = not claimable (add it to this line's cost), True = claimable.
    vat_claimable = models.BooleanField(null=True, blank=True)
    # Why, as a code from apps.tax.input_vat.REASON_LABELS (private_use, exempt, ...).
    vat_reason = models.CharField(max_length=30, blank=True, default='', db_default='')
    # What was actually booked when the bill journal posted (the final decision, kept for the worksheet).
    vat_claimed = MoneyField(default=0, db_default=0)       # went to Input VAT
    vat_to_cost = MoneyField(default=0, db_default=0)       # added to this line's own cost
    vat_decision_code = models.CharField(max_length=30, blank=True, default='', db_default='')
    vat_decision_text = models.CharField(max_length=300, blank=True, default='', db_default='')
    # A line that bills goods already received on a purchase order (clears Goods Received Not Invoiced).
    po_item = models.ForeignKey(
        'purchases.PurchaseOrderItem', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='bill_items',
    )
    po_quantity = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # GRNI cleared by this line when it was booked.
    grni_cleared = MoneyField(default=0, db_default=0)

    class Meta:
        ordering = ['created_at']


class BillPayment(TenantAwareModel):
    CASH = 'cash'; BANK = 'bank_transfer'; CHEQUE = 'cheque'; POS = 'pos'
    METHOD_CHOICES = [(m, m) for m in [CASH, BANK, CHEQUE, POS]]

    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name='payments')
    amount = MoneyField()
    payment_date = models.DateField()
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=CASH)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bill_payments_recorded')

    class Meta:
        ordering = ['-created_at']
