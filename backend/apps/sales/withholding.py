"""
Tax withheld BY A CUSTOMER from what they pay us (0.4.3 work package D).

The rules (accountant and tax rulings, 2026-11-25):

* The base NEVER includes VAT. Invoice 2,150 = 2,000 + 150 VAT, customer withholds
  10%: tax 200 (not 215), cash 1,950. A part payment uses its ex-VAT share.
* On payment:  DR Bank (cash received)  DR WHT Receivable (tax withheld)
               CR Accounts Receivable (gross applied to the invoice).
  The invoice reads "settled" at the gross. Bank reconciliation matches the cash.
* The customer owes us a WHT credit note (certificate). Until it arrives the
  record is flagged "WHT credit note outstanding".
* Certificate arrives:  DR Income tax payable, CR WHT Receivable.
* Never supported after the write-off period (a setting, 12 months by default,
  left for the outside accountant):  DR Tax expense, CR WHT Receivable. A manager
  action with a reason.
* The system PROPOSES the tax at the chosen rate and warns when the amount
  entered differs; it never blocks (the customer decides what they withhold).

Rates are never hard-coded here. The caller names a kind of payment from the editable,
dated rate schedule (apps.tax.wht, the same one purchases use), or a row of the older
WHTRate list, or types a percentage. A typed percentage always wins. When the schedule
has no row for the kind of payment on the payment date, the named older row is used.
(The no-TIN doubling and the small-supplier exemption are rules for when WE withhold;
here the customer decides what they keep back, so only the schedule rate is proposed.)

Functions other work packages call:
  withholding_summary(invoice)        gross / tax / cash of the live payments
  reverse_for_invoice(invoice)        mark the invoice's withholdings reversed (a void)
  cash_handling.assert_reversal_allowed(invoice)   see cash_handling.py
"""

import logging
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.utils import round_money

from . import rules
from .cash_models import SaleWithholding

logger = logging.getLogger(__name__)
Z = Decimal("0")
CENT = Decimal("0.01")


def ex_vat_base(invoice, amount):
    """The part of `amount` that is NOT VAT: amount x (total - VAT) / total."""
    amount = Decimal(str(amount))
    total = Decimal(str(invoice.total_amount or 0))
    tax = Decimal(str(invoice.tax_amount or 0))
    if total <= Z or tax <= Z:
        return round_money(amount)
    return round_money(amount * (total - tax) / total)


PAYEE_TYPES = ("company", "individual")


def resolve_rate_with_source(organisation, wht_rate_id=None, rate_percent=None, payment_type=None,
                             payee_type="company", payment_date=None):
    """(percent, rate_id, source) with source 'typed' | 'schedule' | 'rate_list'.

    Order: a typed percentage; then the schedule row for `payment_type` in force on
    `payment_date` (today by default), company or individual column according to how WE
    are paid; then the named row of the older rate list. Only this organisation's own
    rows are ever read."""
    if rate_percent not in (None, ""):
        pct = Decimal(str(rate_percent))
        if pct < Z or pct > Decimal("100"):
            raise ValueError("The withholding rate must be between 0 and 100 percent.")
        return pct, (wht_rate_id or None), "typed"
    if payment_type:
        from apps.tax.wht import schedule_rate_for
        row = schedule_rate_for(organisation, payment_type, payment_date or timezone.localdate())
        if row is not None:
            pct = row.individual_rate if payee_type == "individual" else row.company_rate
            return Decimal(str(pct)), None, "schedule"
        if not wht_rate_id:
            raise ValueError("There is no rate in your withholding tax schedule for this kind of payment on "
                             "that date. Choose another rate or type the percentage.")
    if wht_rate_id:
        from apps.tax.models import WHTRate
        rate = WHTRate.objects.filter(id=wht_rate_id, organisation=organisation).first()
        if rate is None:
            raise ValueError("That withholding rate was not found.")
        return Decimal(str(rate.company_rate)), rate.id, "rate_list"
    raise ValueError("Choose a withholding rate or type the percentage.")


def resolve_rate(organisation, wht_rate_id=None, rate_percent=None, payment_type=None,
                 payee_type="company", payment_date=None):
    """(percent, rate_id). See resolve_rate_with_source."""
    pct, rate_id, _source = resolve_rate_with_source(
        organisation, wht_rate_id, rate_percent, payment_type, payee_type, payment_date)
    return pct, rate_id


def schedule_choices(organisation, on_date=None):
    """The kinds of payment in the schedule that have a rate in force on `on_date`, with both rates:
    what the receipt screen offers."""
    from apps.tax.wht import payment_types, schedule_rate_for
    on_date = on_date or timezone.localdate()
    out = []
    for code, _label in payment_types(organisation):
        row = schedule_rate_for(organisation, code, on_date)
        if row is not None:
            out.append({"code": code, "label": row.label,
                        "company_rate": str(row.company_rate), "individual_rate": str(row.individual_rate)})
    return out


def propose(invoice, amount, wht_rate_id=None, rate_percent=None, payment_type=None,
            payee_type="company", payment_date=None):
    """What the customer should withhold from a payment of `amount` (gross)."""
    pct, rate_id, source = resolve_rate_with_source(
        invoice.organisation, wht_rate_id, rate_percent, payment_type, payee_type, payment_date)
    base = ex_vat_base(invoice, amount)
    tax = round_money(base * pct / Decimal("100"))
    return {
        "rate_percent": pct, "wht_rate_id": rate_id, "base_amount": base,
        "proposed_amount": tax, "cash_to_receive": round_money(Decimal(str(amount)) - tax),
        "rate_source": source,
    }


def withholding_tolerance(proposed):
    """How far above the system's own figure the customer's amount may be without extra proof:
    the larger of NGN 1 or 1 percent of the proposal."""
    return max(Decimal("1.00"), round_money(Decimal(str(proposed)) * Decimal("0.01")))


def make_spec(wht_rate_id=None, rate_percent=None, amount=None, certificate_reference="",
              certificate_date=None, payer_tin="", notes="", payment_type=None, payee_type=None):
    """Tidy the optional WHT fields of a request into one dict (or None)."""
    if wht_rate_id in (None, "") and rate_percent in (None, "") and amount in (None, "") \
            and not payment_type:
        return None
    return {
        "payment_type": payment_type or None, "payee_type": payee_type or "company",
        "wht_rate_id": wht_rate_id or None, "rate_percent": rate_percent, "amount": amount,
        "certificate_reference": certificate_reference or "", "certificate_date": certificate_date,
        "payer_tin": payer_tin or "", "notes": notes or "",
    }


def create_for_payment(payment, invoice, spec):
    """Record the tax the customer withheld from `payment` and mark the payment's
    wht_amount. Must run BEFORE the payment's journal is posted (the journal
    reads it). Returns (SaleWithholding or None, warning text or "")."""
    if not spec:
        return None, ""
    gross = Decimal(str(payment.amount))
    entered = spec.get("amount")
    rate_given = (spec.get("rate_percent") not in (None, "") or spec.get("wht_rate_id")
                  or spec.get("payment_type"))
    if rate_given:
        calc = propose(invoice, gross, spec.get("wht_rate_id"), spec.get("rate_percent"),
                       spec.get("payment_type"), spec.get("payee_type") or "company")
        pct, rate_id, base, proposed = (
            calc["rate_percent"], calc["wht_rate_id"], calc["base_amount"], calc["proposed_amount"])
    else:
        pct, rate_id, base, proposed = Z, None, ex_vat_base(invoice, gross), Z
    if entered not in (None, "") and not rate_given:
        # An amount with no rate or kind of payment cannot be checked against anything.
        raise ValueError("Choose the kind of payment, or type the rate, when you enter the tax withheld.")
    amount = round_money(Decimal(str(entered))) if entered not in (None, "") else proposed
    if amount < Z:
        raise ValueError("The tax withheld cannot be negative.")
    if amount == Z:
        return None, ""
    if amount > gross:
        raise ValueError("The tax withheld cannot be more than the payment itself.")
    if payment.method == "credit_applied":
        raise ValueError("Store credit is not a cash payment: no tax is withheld from it.")

    # More than the system's own figure (plus a small tolerance) is the one way this field could be
    # used to overstate a tax credit, so it takes a manager and the customer's credit note reference.
    actor = getattr(payment, "received_by", None)
    above = amount - proposed > withholding_tolerance(proposed)
    certificate = (spec.get("certificate_reference") or "").strip()
    if above:
        from apps.core.permissions import has_minimum_role
        if actor is None or not has_minimum_role(actor, invoice.organisation, "manager"):
            raise ValueError(
                f"The tax withheld ({amount:,.2f}) is more than the expected "
                f"{proposed:,.2f} ({pct}% of {base:,.2f} before VAT). Only a manager can record a higher figure.")
        if not certificate:
            raise ValueError(
                f"The tax withheld ({amount:,.2f}) is more than the expected "
                f"{proposed:,.2f} ({pct}% of {base:,.2f} before VAT). Enter the reference on the customer's credit note to record it.")

    warning = ""
    if rate_given and abs(amount - proposed) > CENT:
        warning = (f"The customer withheld {amount:,.2f} but {pct}% of the amount before VAT "
                   f"({base:,.2f}) is {proposed:,.2f}. Check the figure on their credit note.")
    customer = invoice.customer
    row = SaleWithholding.objects.create(
        organisation=invoice.organisation, invoice=invoice, payment=payment,
        wht_rate_id=rate_id, rate_percent=pct, base_amount=base, proposed_amount=proposed,
        amount=amount, withheld_on=timezone.localdate(),
        payer_tin=(spec.get("payer_tin") or (getattr(customer, "tin", "") if customer else "") or "")[:50],
        certificate_reference=(spec.get("certificate_reference") or "")[:100],
        certificate_date=spec.get("certificate_date"),
        notes=(spec.get("notes") or "")[:300],
    )
    payment.wht_amount = amount
    payment.save(update_fields=["wht_amount"])
    _audit(actor, invoice.organisation, row, "recorded", {
        "amount": {"old": None, "new": str(amount)},
        "rate_percent": {"old": None, "new": str(pct)},
        "proposed_amount": {"old": None, "new": str(proposed)},
        "above_proposal": {"old": None, "new": bool(above)},
        "certificate_reference": {"old": None, "new": certificate[:100]},
    })
    return row, warning


# ── summaries ───────────────────────────────────────────────────────────────

def withholding_summary(invoice):
    """What the live payments on an invoice were worth: the gross settled against it,
    the tax customers withheld, and the cash that really arrived. A refund of
    money must never exceed `cash`."""
    from .models import SalePayment
    gross = wht = Z
    for p in SalePayment.objects.filter(invoice=invoice, amount__gt=0).exclude(cheque_status="bounced"):
        gross += Decimal(str(p.amount))
        wht += Decimal(str(p.wht_amount or 0))
    return {"gross": gross, "wht": wht, "cash": gross - wht}


def reverse_for_invoice(invoice):
    """A void or delete: the receipt entries are mirrored by the invoice reversal
    (their WHT Receivable lines included), so only the records need marking."""
    return SaleWithholding.objects.filter(
        organisation=invoice.organisation, invoice=invoice,
        status=SaleWithholding.Status.OUTSTANDING,
    ).update(status=SaleWithholding.Status.REVERSED)


def write_off_due_date(row):
    """The first day an unsupported withholding may be written off."""
    months = rules.wht_write_off_months()
    d = row.withheld_on
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    day = min(d.day, [31, 29 if year % 4 == 0 and (year % 100 or year % 400 == 0) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)


# ── the two later steps ─────────────────────────────────────────────────────

def _audit(actor, organisation, row, action, changes):
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=AuditLog.UPDATE, user=actor, organisation=organisation,
            model_name="SaleWithholding", object_id=str(row.id),
            object_repr=f"WHT {row.amount} on {row.invoice.invoice_number} - {action}",
            changes=changes,
        )
    except Exception:  # pragma: no cover - the audit line must never undo the money step
        logger.warning("audit for WHT %s failed", row.id, exc_info=True)


@transaction.atomic
def mark_supported(row, actor, certificate_reference, certificate_date=None, payer_tin=""):
    """The customer's WHT credit note has arrived: the withheld tax now counts
    against what we owe in income tax. DR Income tax payable, CR WHT Receivable."""
    from apps.accounting.foundation_accounts import income_tax_payable_account, wht_receivable_account
    from apps.accounting.services import AccountingService

    row = SaleWithholding.objects.select_for_update().get(pk=row.pk, organisation_id=row.organisation_id)
    if row.status != SaleWithholding.Status.OUTSTANDING:
        raise ValueError("This withholding is already " + row.get_status_display().lower() + ".")
    certificate_reference = (certificate_reference or "").strip()
    if not certificate_reference:
        raise ValueError("Enter the reference number on the customer's WHT credit note.")
    org = row.organisation
    amount = Decimal(str(row.amount))
    AccountingService.post_journal_entry(
        org, f"WHT credit note received - {row.invoice.invoice_number}",
        timezone.localdate(),
        [(income_tax_payable_account(org), amount, Z), (wht_receivable_account(org), Z, amount)],
        actor, ref=f"WHT-{row.invoice.invoice_number}", source_type="wht_supported",
        source_ref=str(row.id),
    )
    row.status = SaleWithholding.Status.SUPPORTED
    row.certificate_reference = certificate_reference[:100]
    row.certificate_date = certificate_date or row.certificate_date
    if payer_tin:
        row.payer_tin = payer_tin[:50]
    row.supported_at = timezone.now()
    row.supported_by = actor
    row.save()
    _audit(actor, org, row, "certificate received", {
        "status": {"old": "outstanding", "new": "supported"},
        "certificate_reference": {"old": "", "new": row.certificate_reference}})
    return row


def tax_expense_account(organisation):
    """Where an unsupported withholding is written to. The organisation's own
    'tax expense' account if it has one, otherwise one is created on the next free
    code after 6700 (it is not one of the mapped roles)."""
    from apps.accounting.models import Account, AccountType
    own = Account.objects.filter(
        organisation=organisation, is_deleted=False, is_active=True,
        account_type=AccountType.EXPENSE, name__icontains="tax expense").first()
    if own:
        return own
    taken = set(Account.objects.filter(organisation=organisation).values_list("code", flat=True))
    for code in range(6710, 6790):
        if str(code) not in taken:
            return Account.objects.create(
                organisation=organisation, code=str(code), name="Tax Expense (withholding written off)",
                account_type=AccountType.EXPENSE, is_active=True)
    raise ValueError("No free account code for Tax Expense. Create the account first.")


@transaction.atomic
def write_off(row, actor, reason, today=None):
    """Give up on a credit note that never came. DR Tax expense, CR WHT Receivable.
    Only after the write-off period, only with a reason (manager action)."""
    from apps.accounting.foundation_accounts import wht_receivable_account
    from apps.accounting.services import AccountingService

    row = SaleWithholding.objects.select_for_update().get(pk=row.pk, organisation_id=row.organisation_id)
    if row.status != SaleWithholding.Status.OUTSTANDING:
        raise ValueError("This withholding is already " + row.get_status_display().lower() + ".")
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise ValueError("Say why the credit note is being written off (at least 5 characters).")
    today = today or timezone.localdate()
    due = write_off_due_date(row)
    if today < due:
        raise ValueError(
            f"A credit note can only be written off {rules.wht_write_off_months()} months after the "
            f"payment. The earliest date for this one is {due:%d %b %Y}.")
    org = row.organisation
    amount = Decimal(str(row.amount))
    AccountingService.post_journal_entry(
        org, f"WHT credit note written off - {row.invoice.invoice_number}", today,
        [(tax_expense_account(org), amount, Z), (wht_receivable_account(org), Z, amount)],
        actor, ref=f"WHT-{row.invoice.invoice_number}", source_type="wht_written_off",
        source_ref=str(row.id),
    )
    row.status = SaleWithholding.Status.WRITTEN_OFF
    row.write_off_reason = reason[:300]
    row.written_off_at = timezone.now()
    row.written_off_by = actor
    row.save()
    _audit(actor, org, row, "written off", {
        "status": {"old": "outstanding", "new": "written_off"},
        "write_off_reason": {"old": "", "new": row.write_off_reason}})
    return row
