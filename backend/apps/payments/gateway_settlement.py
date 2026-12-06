"""
Settling card / hosted-checkout money into the bank (0.4.3 work package D).

Receipt (done when the customer pays):   DR Gateway clearing, CR AR
Settlement (done here):                  DR Bank        (what the provider paid in)
                                         DR Gateway fees (what the provider kept)
                                         CR Gateway clearing (the receipts it settles)

A person picks the receipts a payout covers and types what reached the bank; the
fee is the difference. Nothing calls a provider.
"""

import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.utils import round_money

from .gateway_settlement_models import GatewaySettlement, GatewaySettlementItem

logger = logging.getLogger(__name__)
Z = Decimal("0")


def refunded_from_clearing(organisation, payment_ids) -> dict:
    """{payment id: amount} already paid back to the customer out of Gateway clearing (a confirmed refund
    of an unsettled card payment). The provider will pay us only what is left, so the settlement
    expects the receipt LESS this, and the difference is never mistaken for a gateway fee."""
    from apps.sales.models import RefundPayout
    out = {}
    rows = RefundPayout.objects.filter(
        organisation=organisation, status=RefundPayout.Status.REFUNDED, source_payment_id__in=list(payment_ids),
    ).values_list("source_payment_id", "liability_amount")
    for pid, amount in rows:
        out[pid] = out.get(pid, Z) + Decimal(str(amount))
    return out


def unsettled_payments(organisation, provider=None):
    """Gateway receipts still sitting in Gateway clearing."""
    from apps.sales.models import SalePayment
    qs = SalePayment.objects.filter(
        organisation=organisation, via_gateway=True, amount__gt=0, gateway_settlement_item__isnull=True,
    ).select_related("invoice", "invoice__customer").order_by("received_at")
    if provider:
        qs = qs.filter(gateway_provider=provider)
    return qs


@transaction.atomic
def settle(organisation, payment_ids, net_amount, actor, provider="", reference="",
           settlement_date=None, fee_amount=None, bank_account=None, notes=""):
    from apps.accounting.foundation_accounts import gateway_clearing_account, gateway_fees_account
    from apps.accounting.services import AccountMappingService, AccountingService
    from apps.sales.models import SalePayment

    ids = list(dict.fromkeys(str(i) for i in (payment_ids or [])))
    if not ids:
        raise ValueError("Pick the card payments this payout covers.")
    pays = list(SalePayment.objects.select_for_update().filter(
        organisation=organisation, id__in=ids).select_related("invoice"))
    if len(pays) != len(ids):
        raise ValueError("One of those payments was not found.")
    for p in pays:
        if not p.via_gateway or Decimal(str(p.amount)) <= Z:
            raise ValueError(f"The payment on {p.invoice.invoice_number} did not come through the payment gateway.")
        if hasattr(p, "gateway_settlement_item"):
            raise ValueError(f"The payment on {p.invoice.invoice_number} has already been settled.")
    refunded = refunded_from_clearing(organisation, [p.id for p in pays])
    expected = {p.id: Decimal(str(p.cash_received)) - refunded.get(p.id, Z) for p in pays}
    gross = sum(expected.values(), Z)
    net = round_money(Decimal(str(net_amount)))
    if net < Z:
        raise ValueError("The amount paid into the bank cannot be negative.")
    if net > gross:
        raise ValueError(
            f"The bank received {net:,.2f} but the payments you picked only add up to {gross:,.2f}. "
            "Pick every payment this payout covers.")
    fee = gross - net
    if fee_amount not in (None, "") and round_money(Decimal(str(fee_amount))) != fee:
        raise ValueError(
            f"The receipts ({gross:,.2f}) less the bank amount ({net:,.2f}) leaves a fee of {fee:,.2f}, "
            f"not {Decimal(str(fee_amount)):,.2f}.")
    if bank_account is not None and (
        bank_account.organisation_id != organisation.id or bank_account.account_type != "asset"
    ):
        raise ValueError("Choose one of your own bank accounts.")
    providers = {p.gateway_provider for p in pays if p.gateway_provider}
    provider = provider or (providers.pop() if len(providers) == 1 else "")
    when = settlement_date or timezone.localdate()
    bank = bank_account or AccountMappingService.resolve(organisation, "bank_account")
    try:
        with transaction.atomic():
            settlement = GatewaySettlement.objects.create(
                organisation=organisation, provider=provider[:40], reference=(reference or "")[:150],
                settlement_date=when, gross_amount=gross, fee_amount=fee, net_amount=net,
                notes=(notes or "")[:300], bank_account=bank_account, settled_by=actor)
    except IntegrityError:
        raise ValueError("That settlement reference was already recorded.")
    lines = []
    if net > Z:
        lines.append((bank, net, Z))
    if fee > Z:
        lines.append((gateway_fees_account(organisation), fee, Z))
    lines.append((gateway_clearing_account(organisation), Z, gross))
    AccountingService.post_journal_entry(
        organisation, f"{provider or 'Gateway'} settlement {reference}".strip(), when, lines, actor,
        ref=(reference or f"SETTLE-{str(settlement.id)[:8].upper()}")[:50],
        source_type="gateway_settlement", source_ref=str(settlement.id))
    for p in pays:
        GatewaySettlementItem.objects.create(
            organisation=organisation, settlement=settlement, payment=p, amount=expected[p.id])
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=AuditLog.CREATE, user=actor, organisation=organisation, model_name="GatewaySettlement",
            object_id=str(settlement.id), object_repr=f"Settled {len(pays)} payment(s): bank {net}, fee {fee}",
            changes={"net": {"old": None, "new": str(net)}, "fee": {"old": None, "new": str(fee)}})
    except Exception:  # pragma: no cover
        logger.warning("audit for settlement %s failed", settlement.id, exc_info=True)
    return settlement
