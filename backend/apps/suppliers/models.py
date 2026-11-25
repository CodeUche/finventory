"""Supplier model."""

from django.db import models
from apps.core.models import TenantAwareModel, MoneyField


class Supplier(TenantAwareModel):
    """Represents a product supplier / vendor."""

    code = models.CharField(max_length=50, db_index=True)
    name = models.CharField(max_length=255)
    contact_person = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    tax_id = models.CharField(max_length=100, blank=True)
    # Is this supplier registered for VAT? 'unknown' (the default, nothing is
    # backfilled) is counted only when the bill carries the supplier tax ID
    # AND the supplier invoice reference (flagged unconfirmed); otherwise "Not counted until checked".
    VAT_YES = 'yes'; VAT_NO = 'no'; VAT_UNKNOWN = 'unknown'
    VAT_REGISTERED_CHOICES = [(VAT_YES, 'Yes'), (VAT_NO, 'No'), (VAT_UNKNOWN, 'Not known')]
    vat_registered = models.CharField(max_length=7, choices=VAT_REGISTERED_CHOICES, default=VAT_UNKNOWN, db_default='unknown')
    # TIN checks. No lookup service is relied on: a person checks the TIN on the tax
    # authority's website and records the date here (see apps/suppliers/tin.py).
    tin_verified_on = models.DateField(null=True, blank=True)
    tin_verified_by = models.ForeignKey(
        'authentication.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    # Why the VAT status was set by hand (the manual override of the conservative rule).
    vat_status_reason = models.CharField(max_length=300, blank=True, default='', db_default='')
    # Withholding tax: who we are paying (rates differ for companies and individuals)
    # and the kind of payment we usually make to them (a code from the WHT schedule).
    PAYEE_COMPANY = 'company'; PAYEE_INDIVIDUAL = 'individual'
    PAYEE_CHOICES = [(PAYEE_COMPANY, 'Company'), (PAYEE_INDIVIDUAL, 'Individual')]
    payee_type = models.CharField(max_length=10, choices=PAYEE_CHOICES, default=PAYEE_COMPANY, db_default='company')
    wht_payment_type = models.CharField(max_length=30, blank=True, default='', db_default='')
    payment_terms_days = models.PositiveSmallIntegerField(default=30)
    notes = models.TextField(blank=True)
    # Take-on opening balance at migration into Audity. Signed: positive = we owe
    # them (credit / payable), negative = they owe us (advance paid).
    opening_balance = MoneyField(default=0)
    # Date of the most recent take-on/opening-balance adjustment.
    opening_balance_date = models.DateField(null=True, blank=True)
    # Optional per-supplier payable control account. Blank falls back to the org
    # AccountMapping 'accounts_payable' role, then to code 2001.
    payable_account = models.ForeignKey(
        'accounting.Account', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='suppliers', limit_choices_to={'is_active': True},
        help_text="GL control account for this supplier. Leave blank to use the organisation default.",
    )
    is_active = models.BooleanField(default=True)

    class Meta(TenantAwareModel.Meta):
        # Unique among LIVE rows only — deletion is soft, and a plain
        # unique_together meant a removed supplier held its code permanently.
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "code"],
                condition=models.Q(is_deleted=False),
                name="uniq_supplier_org_code",
            ),
        ]

    def __str__(self):
        return f"{self.code} – {self.name}"
