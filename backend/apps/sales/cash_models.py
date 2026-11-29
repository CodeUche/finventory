"""
Cash-handling records for sales (0.4.3 work package D).

* SaleWithholding  tax a CUSTOMER withheld from a payment to us. One row per
                   payment. The journal for it is posted with the receipt
                   (DR Bank net, DR WHT Receivable, CR AR gross); this row keeps
                   the certificate details and the "credit note outstanding"
                   state until the certificate arrives.
* BankDeposit      one trip to the bank: a batch of cheques banked together,
                   matching the paying-in slip (DR Bank, CR Undeposited funds).

Both are imported by apps.sales.models so Django finds them.
"""

from django.conf import settings
from django.db import models

from apps.core.models import MoneyField, TenantAwareModel


class SaleWithholding(TenantAwareModel):
    class Status(models.TextChoices):
        OUTSTANDING = "outstanding", "WHT credit note outstanding"
        SUPPORTED = "supported", "Certificate received"
        WRITTEN_OFF = "written_off", "Written off"
        REVERSED = "reversed", "Reversed (sale voided)"

    invoice = models.ForeignKey("sales.Invoice", on_delete=models.PROTECT, related_name="withholdings")
    payment = models.OneToOneField("sales.SalePayment", on_delete=models.PROTECT, related_name="withholding")

    # What was withheld and how it was worked out. The base never includes VAT.
    wht_rate_id = models.UUIDField(null=True, blank=True)
    rate_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    base_amount = MoneyField(default=0, help_text="The payment's share that is NOT VAT.")
    proposed_amount = MoneyField(default=0, help_text="What the system worked out at the chosen rate.")
    amount = MoneyField(default=0, help_text="What the customer actually withheld.")
    withheld_on = models.DateField()

    # The certificate (credit note) the customer owes us.
    payer_tin = models.CharField(max_length=50, blank=True)
    certificate_reference = models.CharField(max_length=100, blank=True)
    certificate_date = models.DateField(null=True, blank=True)
    notes = models.CharField(max_length=300, blank=True)

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OUTSTANDING, db_index=True)
    supported_at = models.DateTimeField(null=True, blank=True)
    supported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    written_off_at = models.DateTimeField(null=True, blank=True)
    written_off_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    write_off_reason = models.CharField(max_length=300, blank=True)

    class Meta(TenantAwareModel.Meta):
        indexes = [models.Index(fields=["organisation", "status"])]

    def __str__(self):
        return f"WHT {self.amount} on {self.invoice_id} ({self.status})"


class BankDeposit(TenantAwareModel):
    deposit_date = models.DateField()
    slip_reference = models.CharField(max_length=100, blank=True)
    total = MoneyField(default=0)
    notes = models.CharField(max_length=300, blank=True)
    bank_account = models.ForeignKey(
        "accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    deposited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta(TenantAwareModel.Meta):
        pass

    def __str__(self):
        return f"Deposit {self.slip_reference or self.id} {self.total}"
