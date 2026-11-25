"""
Gateway settlement (0.4.3 work package D).

Card and hosted-checkout money is not in the bank when the customer pays: the
provider (Paystack, Flutterwave) holds it and pays out later, minus its fee. Each
receipt sits in Gateway Clearing until a settlement is recorded here:

    DR Bank (what the provider paid in)
    DR Gateway fees expense (what the provider kept)
    CR Gateway Clearing (the gross card receipts it settles)

This is a record a person enters from the provider's settlement report (or
statement line). Nothing here calls a provider.
"""

from django.conf import settings
from django.db import models

from apps.core.models import MoneyField, TenantAwareModel


class GatewaySettlement(TenantAwareModel):
    provider = models.CharField(max_length=40, blank=True)
    reference = models.CharField(max_length=150, blank=True, help_text="The provider's settlement / payout reference.")
    settlement_date = models.DateField()
    gross_amount = MoneyField(default=0, help_text="Card receipts this payout settles.")
    fee_amount = MoneyField(default=0, help_text="What the provider kept.")
    net_amount = MoneyField(default=0, help_text="What reached the bank.")
    notes = models.CharField(max_length=300, blank=True)
    bank_account = models.ForeignKey(
        "accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    settled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta(TenantAwareModel.Meta):
        constraints = [
            # The same provider payout cannot be recorded twice.
            models.UniqueConstraint(
                fields=["organisation", "provider", "reference"],
                condition=~models.Q(reference=""),
                name="unique_gateway_settlement_reference",
            )
        ]

    def __str__(self):
        return f"{self.provider or 'Gateway'} settlement {self.reference or self.id}"


class GatewaySettlementItem(TenantAwareModel):
    """A receipt this settlement cleared. One receipt clears once."""

    settlement = models.ForeignKey(GatewaySettlement, on_delete=models.CASCADE, related_name="items")
    payment = models.OneToOneField(
        "sales.SalePayment", on_delete=models.PROTECT, related_name="gateway_settlement_item")
    amount = MoneyField(default=0)

    class Meta(TenantAwareModel.Meta):
        pass
