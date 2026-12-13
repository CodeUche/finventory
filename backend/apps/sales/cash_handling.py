"""
Where received money sits, and the two cheque actions (0.4.3 work package D).

Money is not "Bank" until it is in the bank:

  cheque received      DR Undeposited funds, CR AR          (never straight to Bank)
  make bank deposit    DR Bank, CR Undeposited funds        (one entry per slip)
  cheque bounced       DR AR, CR Bank (or Undeposited funds if it was never
                       banked), plus an optional bank charge DR Bank charges, CR Bank
  card / gateway       DR Gateway clearing, CR AR           (see apps.payments.gateway_settlement)

Functions other work packages call:
  receipt_account(organisation, payment)  the account a receipt is debited to
  cash_account_now(payment)               the account holding that money today
  assert_reversal_allowed(invoice)        refuses to MIRROR-reverse cash that has moved on
"""

import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.utils import round_money

logger = logging.getLogger(__name__)
Z = Decimal("0")


def receipt_account(organisation, payment):
    """The asset account a payment's CASH is debited to when it is received."""
    from apps.accounting.foundation_accounts import gateway_clearing_account, undeposited_funds_account
    from apps.accounting.services import AccountingService

    if getattr(payment, "via_gateway", False):
        return gateway_clearing_account(organisation)
    if payment.method == "cheque":
        return undeposited_funds_account(organisation)
    return AccountingService.tender_asset_account(organisation, payment.method)


def _mapped_bank(organisation, bank_account=None):
    from apps.accounting.services import AccountMappingService
    return bank_account or AccountMappingService.resolve(organisation, "bank_account")


def cash_account_now(payment):
    """Where this payment's money sits TODAY (after any deposit / settlement)."""
    org = payment.organisation
    if payment.cheque_status == "deposited" and payment.bank_deposit_id:
        return _mapped_bank(org, payment.bank_deposit.bank_account)
    item = getattr(payment, "gateway_settlement_item", None) if payment.via_gateway else None
    if item is not None:
        return _mapped_bank(org, item.settlement.bank_account)
    return receipt_account(org, payment)


def assert_reversal_allowed(invoice):
    """The invoice void / delete MIRRORS every entry the invoice owns. That is only
    right while the cash is still where the receipt put it. Once a cheque is banked
    or bounced, a gateway receipt is settled, or a withholding certificate is used,
    a mirror would credit the wrong account. Refuse in plain words instead.

    A settled gateway receipt is NOT refused any more: the void leaves the money owed in 2060
    and the refund is paid out of the account where the money sits now (`cash_account_now`)."""
    from .cash_models import SaleWithholding
    from .models import SalePayment

    pays = list(SalePayment.objects.filter(invoice=invoice, amount__gt=0))
    for p in pays:
        if p.cheque_status in ("deposited", "bounced"):
            raise ValueError(
                "A cheque on this invoice has already been banked or has bounced, so the sale can no "
                "longer be voided in one step. Record a refund or a return instead.")
    if SaleWithholding.objects.filter(
        organisation=invoice.organisation, invoice=invoice,
        status__in=[SaleWithholding.Status.SUPPORTED, SaleWithholding.Status.WRITTEN_OFF],
    ).exists():
        raise ValueError(
            "The customer's tax credit note on this invoice has already been used. "
            "Ask your accountant to adjust it before changing this sale.")


# ── make bank deposit ───────────────────────────────────────────────────────

def undeposited_cheques(organisation):
    from .models import SalePayment
    return SalePayment.objects.filter(
        organisation=organisation, method="cheque", cheque_status="undeposited", amount__gt=0,
    ).select_related("invoice", "invoice__customer").order_by("received_at")


@transaction.atomic
def deposit_cheques(organisation, payment_ids, actor, deposit_date=None, slip_reference="",
                    expected_total=None, bank_account=None, notes=""):
    """Bank several cheques in ONE entry that matches the paying-in slip:
    DR Bank (total), CR Undeposited funds (total)."""
    from apps.accounting.foundation_accounts import undeposited_funds_account
    from apps.accounting.services import AccountingService
    from .cash_models import BankDeposit
    from .models import SalePayment

    ids = list(dict.fromkeys(str(i) for i in (payment_ids or [])))
    if not ids:
        raise ValueError("Pick at least one cheque to bank.")
    pays = list(SalePayment.objects.select_for_update().filter(
        organisation=organisation, id__in=ids).select_related("invoice"))
    if len(pays) != len(ids):
        raise ValueError("One of those cheques was not found.")
    for p in pays:
        if p.method != "cheque" or p.cheque_status != "undeposited" or Decimal(str(p.amount)) <= Z:
            raise ValueError(
                f"The payment on {p.invoice.invoice_number} is not a cheque waiting to be banked.")
    total = sum((Decimal(str(p.cash_received)) for p in pays), Z)
    if expected_total not in (None, ""):
        if round_money(Decimal(str(expected_total))) != round_money(total):
            raise ValueError(
                f"The cheques add up to {total:,.2f} but the paying-in slip says "
                f"{Decimal(str(expected_total)):,.2f}. Check which cheques are on the slip.")
    if bank_account is not None and (
        bank_account.organisation_id != organisation.id or bank_account.account_type != "asset"
    ):
        raise ValueError("Choose one of your own bank accounts.")
    when = deposit_date or timezone.localdate()
    bank = _mapped_bank(organisation, bank_account)
    deposit = BankDeposit.objects.create(
        organisation=organisation, deposit_date=when, slip_reference=(slip_reference or "")[:100],
        total=total, notes=(notes or "")[:300], bank_account=bank_account, deposited_by=actor)
    AccountingService.post_journal_entry(
        organisation, (f"Bank deposit {slip_reference}".strip() + f" ({len(pays)} cheque(s))"), when,
        [(bank, total, Z), (undeposited_funds_account(organisation), Z, total)],
        actor, ref=(slip_reference or f"DEP-{str(deposit.id)[:8].upper()}")[:50],
        source_type="bank_deposit", source_ref=str(deposit.id),
    )
    SalePayment.objects.filter(id__in=[p.id for p in pays]).update(
        cheque_status="deposited", bank_deposit=deposit)
    _audit(actor, organisation, "BankDeposit", deposit,
           f"Banked {len(pays)} cheque(s) totalling {total}", {"total": {"old": None, "new": str(total)}})
    return deposit


# ── bounced cheque ──────────────────────────────────────────────────────────

@transaction.atomic
def bounce_cheque(payment, actor, reason="", bank_charge=Z, bounce_date=None):
    """The cheque did not clear. The customer owes the money again:
    DR AR, CR Bank (or Undeposited funds when it was never banked); an optional
    bank charge is DR Bank charges, CR Bank. The invoice is re-opened."""
    from apps.accounting.foundation_accounts import wht_receivable_account
    from apps.accounting.services import AccountMappingService, AccountingService
    from apps.credits.services import CreditService
    from . import ledger
    from .cash_models import SaleWithholding
    from .models import Invoice, SalePayment

    # of=("self",): bank_deposit is a nullable join, and Postgres refuses FOR UPDATE on the nullable side
    payment = SalePayment.objects.select_for_update(of=("self",)).select_related(
        "invoice", "bank_deposit").get(pk=payment.pk, organisation_id=payment.organisation_id)
    org = payment.organisation
    AccountingService.assert_period_open(
        org, bounce_date or timezone.localdate(), actor, ref=str(payment.id), source="cheque_bounce")
    if payment.method != "cheque" or payment.cheque_status not in ("undeposited", "deposited"):
        raise ValueError("Only a cheque that has not bounced already can be marked as bounced.")
    invoice = Invoice.objects.select_for_update().get(pk=payment.invoice_id)
    if invoice.status == Invoice.Status.VOIDED:
        raise ValueError("This invoice is voided.")
    if invoice.status == Invoice.Status.PROFORMA:
        raise ValueError("A cheque taken as a deposit on a proforma cannot be marked as bounced here. "
                         "Ask your manager to correct it.")
    bank_charge = Decimal(str(bank_charge or 0))
    if not bank_charge.is_finite():
        raise ValueError("The bank charge must be a number.")
    bank_charge = round_money(bank_charge)
    if bank_charge < Z:
        raise ValueError("The bank charge cannot be negative.")
    if bank_charge > Decimal(str(payment.amount)):
        raise ValueError("The bank charge cannot be more than the cheque itself.")
    when = bounce_date or timezone.localdate()

    gross = Decimal(str(payment.amount))
    wht = Decimal(str(payment.wht_amount or 0))
    cash = gross - wht
    held_in = cash_account_now(payment)                      # Undeposited funds, or the bank it went to
    bank = _mapped_bank(org, payment.bank_deposit.bank_account if payment.bank_deposit_id else None)
    lines = [(ledger._ar(org, invoice), gross, Z), (held_in, Z, cash)]
    if wht > Z:
        lines.append((wht_receivable_account(org), Z, wht))
    if bank_charge > Z:
        lines += [(AccountMappingService.resolve(org, "bank_charges_account"), bank_charge, Z),
                  (bank, Z, bank_charge)]
    AccountingService.post_journal_entry(
        org, f"Bounced cheque {payment.cheque_number or payment.reference} - {invoice.invoice_number}".strip(),
        when, lines, actor, ref=invoice.invoice_number, source_type="cheque_bounce",
        source_ref=str(payment.id))

    # the books say the customer owes it again; the invoice and customer record must agree
    was_deposited = payment.cheque_status == "deposited"
    payment.cheque_status = "bounced"
    payment.bounced_at = timezone.now()
    payment.bounce_charge = bank_charge
    if reason:
        payment.notes = (payment.notes + f"\nBounced: {reason}").strip()[:1000]
    payment.save(update_fields=["cheque_status", "bounced_at", "bounce_charge", "notes"])
    SalePayment.objects.create(
        organisation=org, invoice=invoice, amount=-gross, method="cheque",
        reference=f"BOUNCED {payment.cheque_number or payment.reference}".strip()[:100],
        received_by=actor, cheque_status="bounced", notes="Bounced cheque reversal",
    )
    SaleWithholding.objects.filter(
        organisation=org, payment=payment, status=SaleWithholding.Status.OUTSTANDING,
    ).update(status=SaleWithholding.Status.REVERSED)

    from . import balances
    credit_used = Decimal(str(invoice.credit_applied or 0))
    invoice.amount_paid = Decimal(str(invoice.amount_paid)) - gross
    invoice.amount_due = balances.balance_due(invoice)
    if invoice.status not in (Invoice.Status.PROFORMA, Invoice.Status.RETURNED):
        if invoice.amount_paid > Z:
            invoice.status = Invoice.Status.PARTIALLY_PAID
        elif invoice.payment_method == Invoice.PaymentMethod.CREDIT:
            invoice.status = Invoice.Status.CREDIT
        elif invoice.due_date and invoice.due_date < when:
            invoice.status = Invoice.Status.OVERDUE
        else:
            invoice.status = Invoice.Status.CONFIRMED
        invoice.status = balances.settled_status(invoice)
    invoice.save(update_fields=["amount_paid", "amount_due", "status", "updated_at"])
    if invoice.customer_id and invoice.status != Invoice.Status.PROFORMA:
        CreditService.record_credit_debit(
            organisation=org, customer=invoice.customer, amount=gross, invoice=invoice,
            due_date=invoice.due_date, recorded_by=actor,
            description=f"Bounced cheque - {invoice.invoice_number}")
    _audit(actor, org, "SalePayment", payment,
           f"Cheque marked bounced ({'banked' if was_deposited else 'not banked'}); charge {bank_charge}",
           {"cheque_status": {"old": "deposited" if was_deposited else "undeposited", "new": "bounced"}})
    return payment


def _audit(actor, organisation, model_name, obj, text, changes):
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=AuditLog.UPDATE, user=actor, organisation=organisation, model_name=model_name,
            object_id=str(obj.id), object_repr=text[:200], changes=changes)
    except Exception:  # pragma: no cover
        logger.warning("audit for %s %s failed", model_name, obj.id, exc_info=True)
