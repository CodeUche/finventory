"""Customer model for retail and wholesale buyers."""

from django.db import models
from django.conf import settings

from apps.core.models import MoneyField, TenantAwareModel


class Customer(TenantAwareModel):
    """
    Represents a buyer (retail customer or wholesale client).

    credit_limit = 0 means no credit allowed (cash only).
    """

    class CustomerType(models.TextChoices):
        RETAIL = "retail", "Retail"
        WHOLESALE = "wholesale", "Wholesale"
        DISTRIBUTOR = "distributor", "Distributor"
        CORPORATE = "corporate", "Corporate"
        CLIENT = "client", "Client"
        PASSENGER = "passenger", "Passenger"
        VIP = "vip", "VIP"
        GOVERNMENT = "government", "Government"
        NGO = "ngo", "NGO"

    code = models.CharField(max_length=50, db_index=True)
    name = models.CharField(max_length=255)
    customer_type = models.CharField(
        max_length=20, choices=CustomerType.choices, default=CustomerType.RETAIL
    )
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    contact_person = models.CharField(max_length=200, blank=True)

    # Credit settings
    credit_limit = MoneyField(default=0, help_text="Maximum outstanding balance allowed")
    payment_terms_days = models.PositiveSmallIntegerField(
        default=0, help_text="Net payment terms in days (0 = cash on delivery)"
    )

    # Denormalised outstanding balance (updated by credit service).
    # Signed: positive = the customer owes us (debit), negative = the customer is
    # in credit (prepayment / unapplied credit note).
    outstanding_balance = MoneyField(default=0)
    # Date of the most recent take-on/opening-balance adjustment (via
    # AccountingService.set_customer_opening_balance) — mirrors Account/Supplier's
    # own opening_balance_date so a per-customer take-on records when it was taken on.
    opening_balance_date = models.DateField(null=True, blank=True)

    # Optional per-customer receivable control account. Blank falls back to the org
    # AccountMapping 'accounts_receivable' role, then to code 1100.
    receivable_account = models.ForeignKey(
        'accounting.Account', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='customers', limit_choices_to={'is_active': True},
        help_text="GL control account for this customer. Leave blank to use the organisation default.",
    )

    # Store credit balance (pre-paid credit the customer can use against future purchases)
    store_credit = MoneyField(default=0, help_text="Pre-paid credit balance redeemable on future sales")

    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    # ── FIRS e-invoicing fields ───────────────────────────────────────────────
    tin = models.CharField(
        max_length=20, blank=True,
        help_text="Customer Tax Identification Number — triggers B2B flow when set.",
    )
    digitax_party_id = models.CharField(
        max_length=100, blank=True,
        help_text="DigiTax-assigned party ID for this customer. Cached after POST /parties.",
    )

    class Meta(TenantAwareModel.Meta):
        # Unique among LIVE rows only. Deletion is a soft delete, so a plain
        # unique_together kept the deleted row in play: a customer code could
        # never be reused once that customer was removed.
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "code"],
                condition=models.Q(is_deleted=False),
                name="uniq_customer_org_code",
            ),
        ]
        indexes = [models.Index(fields=["organisation", "name"])]
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} – {self.name}"

    @property
    def available_credit(self):
        return max(self.credit_limit - self.outstanding_balance, 0)

    @property
    def is_credit_blocked(self) -> bool:
        return self.outstanding_balance >= self.credit_limit and self.credit_limit > 0


class CustomerDebit(TenantAwareModel):
    """A manual debit charge raised against a customer outside of an invoice."""

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="debits")
    amount = MoneyField()
    reference = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    debit_date = models.DateField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta(TenantAwareModel.Meta):
        ordering = ["-debit_date"]

    def __str__(self):
        return f"Debit {self.reference or self.id} – {self.customer.name} – {self.amount}"


class StoreCreditMovement(TenantAwareModel):
    """One line in a customer's store-credit ledger.

    The balance is NEVER typed: it is the sum of these rows (positive = credit
    added, negative = credit spent or paid out). Customer.store_credit is only a
    cached copy of that sum, written by apps.customers.store_credit under a row
    lock, in the same transaction as the movement. Every naira of credit traces
    to a receipt, a return, a void or a documented opening entry.
    """

    class Kind(models.TextChoices):
        TOPUP = "topup", "Top-up"
        SPENT = "spent", "Used on sale"
        RETURNED = "returned", "Returned to credit"
        VOID_RESTORED = "void_restored", "Reversed on void"
        CASH_OUT = "cash_out", "Cashed out"
        OPENING = "opening", "Opening balance"

    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        BANK_TRANSFER = "bank_transfer", "Bank transfer"
        CARD = "card", "Card / POS"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="store_credit_movements")
    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    # signed: + adds credit, - uses it
    amount = MoneyField()
    balance_after = MoneyField()
    entry_date = models.DateField()
    # SC-0007 on a top-up; blank on the other kinds
    receipt_number = models.CharField(max_length=30, blank=True, db_index=True)
    method = models.CharField(max_length=20, blank=True)
    bank_account = models.ForeignKey(
        "accounting.Account", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="The bank/cash account that took the money (top-up) or paid it out.",
    )
    reference = models.CharField(max_length=100, blank=True)
    note = models.TextField(blank=True)
    invoice = models.ForeignKey(
        "sales.Invoice", null=True, blank=True, on_delete=models.SET_NULL, related_name="store_credit_movements",
    )
    # return number / request id / opening-entry reference
    source_ref = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    # The till shift whose drawer took (or paid out) this cash, so the end-of-day
    # count agrees with the ledger. Only set for cash.
    till_session = models.ForeignKey(
        "pos.TillSession", null=True, blank=True, on_delete=models.SET_NULL, related_name="store_credit_movements",
    )

    class Meta(TenantAwareModel.Meta):
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["organisation", "customer", "created_at"]),
            models.Index(fields=["organisation", "created_at"], name="sc_move_org_created_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "receipt_number"],
                condition=~models.Q(receipt_number=""),
                name="uniq_store_credit_receipt_per_org",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} {self.amount} ({self.customer_id})"

    def delete(self, *args, **kwargs):  # the ledger is append-only
        raise models.ProtectedError("Store credit movements cannot be deleted.", {self})
