"""
Withholding tax on PURCHASES: our client withholds tax from what it pays a supplier and pays
that tax over to the Service by the 21st of the next month.

Entries (accountant ruling, 2026-11-25):

    The bill (unchanged):        DR Cost / Inventory, DR Input VAT        CR Accounts Payable (gross)
    Paying the bill, WHT taken:  DR Accounts Payable (gross settled)      CR Bank (net)  CR WHT Payable
    Paying the tax over:         DR WHT Payable                           CR Bank

Rules (tax ruling, 2026-11-25; the outside adviser must still confirm them):

* The base the rate is applied to EXCLUDES VAT. For a part payment, the payment is cut into its
  VAT-free share (payment x bill subtotal / bill total).
* The rate comes from the organisation's editable schedule (``WHTScheduleRate``): the row for the
  payment type with the latest ``effective_from`` on or before the payment date. Company and
  individual payees have their own columns. NOTHING here is a rate: the defaults below are only
  what is seeded the first time an organisation opens the schedule, and they are ordinary rows
  the organisation can edit.
* A supplier with no valid TIN is charged twice the rate (``WHTSettings.no_tin_multiplier``).
* A supplier WITH a valid TIN and a payment base under ``WHTSettings.small_vendor_threshold``
  (NGN 2,000,000) is exempt: rate 0.
* The tax is due by the ``remit_by_day`` (21st) of the month after the payment.
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction

ZERO = Decimal("0")
HUNDRED = Decimal("100")
MAX_NO_TIN_MULTIPLIER = Decimal("3")   # the no-TIN rate is at most 3x the normal one

# Seeded once per organisation; afterwards they are ordinary editable rows.
# (code, label, company %, individual %)
DEFAULT_SCHEDULE = [
    ("goods", "Supply of goods (not by a manufacturer or producer)", "2", "2"),
    ("other_services", "Other services", "2", "2"),
    ("professional", "Consultancy, professional, technical, management and commission fees", "5", "5"),
    ("rent", "Rent, hire and lease", "10", "10"),
    ("royalty", "Royalty", "10", "5"),
    ("dividends_interest", "Dividends and interest", "10", "10"),
    ("construction_works", "Construction (roads, bridges, buildings, power plants)", "2", "2"),
    ("construction_other", "Other construction and related works", "5", "5"),
    ("brokerage", "Brokerage", "5", "5"),
]
DEFAULT_EFFECTIVE_FROM = date(2025, 1, 1)   # the Deduction of Tax at Source Regulations 2024 took effect then
DEFAULT_SCHEDULE_SOURCE = (
    "Starting rates from a tax summary of the Deduction of Tax at Source (Withholding) Regulations 2024. "
    "Your tax adviser must confirm them. Change a rate by adding a new row with the date it starts."
)


def q2(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_settings(organisation):
    from .models import WHTSettings
    row, _ = WHTSettings.objects.get_or_create(organisation=organisation)
    return row


def seed_default_schedule(organisation):
    """Create the starting schedule when the organisation has none. Returns how many rows were made.
    Safe to call any number of times: it never touches a schedule that already exists."""
    from .models import WHTScheduleRate
    if WHTScheduleRate.objects.filter(organisation=organisation).exists():
        return 0
    rows = [
        WHTScheduleRate(organisation=organisation, payment_type=code, label=label,
                        company_rate=Decimal(c), individual_rate=Decimal(i),
                        effective_from=DEFAULT_EFFECTIVE_FROM, notes=DEFAULT_SCHEDULE_SOURCE[:300])
        for code, label, c, i in DEFAULT_SCHEDULE
    ]
    WHTScheduleRate.objects.bulk_create(rows)
    return len(rows)


def payment_types(organisation):
    """[(code, label)] the organisation can choose from (newest label per code)."""
    from .models import WHTScheduleRate
    seed_default_schedule(organisation)
    seen = {}
    for r in WHTScheduleRate.objects.filter(organisation=organisation, is_active=True).order_by("payment_type", "-effective_from"):
        seen.setdefault(r.payment_type, r.label)
    return list(seen.items())


def schedule_rate_for(organisation, payment_type, on_date):
    """The schedule row in force for this payment type on this date, or None."""
    from .models import WHTScheduleRate
    seed_default_schedule(organisation)
    return (WHTScheduleRate.objects
            .filter(organisation=organisation, payment_type=payment_type, is_active=True,
                    effective_from__lte=on_date)
            .order_by("-effective_from").first())


def due_date_for(deduction_date, remit_by_day=21):
    y, m = (deduction_date.year + 1, 1) if deduction_date.month == 12 else (deduction_date.year, deduction_date.month + 1)
    return date(y, m, min(remit_by_day, calendar.monthrange(y, m)[1]))


def vat_free_part(bill, amount) -> Decimal:
    """The part of a payment that is NOT VAT: payment x subtotal / total (whole payment if no VAT)."""
    total = Decimal(str(bill.total_amount or 0))
    sub = Decimal(str(bill.subtotal or 0))
    amount = Decimal(str(amount))
    if total <= ZERO or sub >= total:
        return q2(amount)
    return q2(amount * sub / total)


def compute_wht(organisation, supplier, payment_type, base, on_date, threshold_base=None) -> dict:
    """Work out the withholding for one payment. Raises ValueError (plain words) when there is no rate.

    `threshold_base` is what the small-supplier exemption is tested against: the whole bill before VAT
    (so paying one big bill in small parts cannot make every part "small"). It defaults to `base`.

    Returns a dict: rate_percent, scheduled_rate_percent, wht_amount, base_amount, note, exempt,
    doubled, schedule_rate (model or None), payment_type_label, due_date."""
    from apps.suppliers import tin as tin_helpers

    sched = schedule_rate_for(organisation, payment_type, on_date)
    if sched is None:
        raise ValueError(
            "There is no withholding tax rate for this kind of payment on %s. Add one in the rate schedule." % on_date)
    cfg = get_settings(organisation)
    individual = bool(supplier) and getattr(supplier, "payee_type", "company") == "individual"
    scheduled = Decimal(str(sched.individual_rate if individual else sched.company_rate))
    base = q2(base)
    has_tin = tin_helpers.has_valid_tin(supplier)
    rate, note, exempt, doubled = scheduled, "", False, False
    test_base = q2(threshold_base) if threshold_base is not None else base
    if has_tin and test_base < Decimal(str(cfg.small_vendor_threshold)):
        rate, exempt = ZERO, True
        note = ("Small supplier exemption: the supplier has a valid TIN and this bill (before VAT) is under %s."
                % format(Decimal(str(cfg.small_vendor_threshold)), ",.0f"))
    elif not has_tin:
        multiplier = min(max(Decimal(str(cfg.no_tin_multiplier)), Decimal("1")), MAX_NO_TIN_MULTIPLIER)
        rate = min(scheduled * multiplier, HUNDRED)        # never more than the whole payment
        doubled = True
        note = ("The supplier has no valid TIN, so the rate is %sx the normal %s%%."
                % (format(multiplier.normalize(), "f"), format(scheduled.normalize(), "f")))
    rate = min(rate, HUNDRED)
    amount = q2(base * rate / HUNDRED)
    return {
        "rate_percent": rate, "scheduled_rate_percent": scheduled, "wht_amount": amount, "base_amount": base,
        "note": note, "exempt": exempt, "doubled": doubled, "schedule_rate": sched,
        "payment_type_label": sched.label, "due_date": due_date_for(on_date, cfg.remit_by_day),
    }


def preview_for_payment(bill, amount, payment_type, on_date) -> dict:
    """What a payment would look like with withholding: used by the pay screen before saving."""
    amount = Decimal(str(amount))
    base = vat_free_part(bill, amount)
    # The small-supplier test uses the whole bill before VAT, not this part payment.
    bill_base = Decimal(str(bill.subtotal or 0)) if Decimal(str(bill.subtotal or 0)) > ZERO else None
    c = compute_wht(bill.organisation, bill.supplier, payment_type, base, on_date,
                    threshold_base=max(bill_base, base) if bill_base is not None else None)
    c["gross_paid"] = amount
    c["net_paid"] = amount - c["wht_amount"]
    return c


def record_deduction(bill, payment, payment_type, on_date):
    """Create the WHTDeduction for a bill payment (call inside the payment's transaction)."""
    from .models import WHTDeduction
    c = preview_for_payment(bill, payment.amount, payment_type, on_date)
    sup = bill.supplier
    return WHTDeduction.objects.create(
        organisation=bill.organisation, bill=bill, bill_payment=payment, supplier=sup,
        supplier_name=sup.name if sup else "", supplier_tin=(getattr(sup, "tax_id", "") or ""),
        payee_type=getattr(sup, "payee_type", "company") if sup else "company",
        payment_type=payment_type, payment_type_label=c["payment_type_label"], schedule_rate=c["schedule_rate"],
        scheduled_rate_percent=c["scheduled_rate_percent"], rate_percent=c["rate_percent"], rate_note=c["note"][:300],
        gross_paid=c["gross_paid"], base_amount=c["base_amount"], wht_amount=c["wht_amount"], net_paid=c["net_paid"],
        deduction_date=on_date, due_date=c["due_date"],
    )


@transaction.atomic
def remit(organisation, deduction_ids, remitted_on, reference, user=None, method="bank_transfer", notes=""):
    """Pay withheld tax over to the Service: DR WHT Payable, CR Bank (or Cash).

    All deductions must belong to this organisation and still be withheld. Returns the WHTRemittance."""
    from apps.accounting.foundation_accounts import wht_payable_account
    from apps.accounting.services import AccountingService, AccountMappingService
    from .models import WHTDeduction, WHTRemittance

    reference = (reference or "").strip()
    if not reference:
        raise ValueError("Enter the payment reference from the tax authority.")
    rows = list(WHTDeduction.objects.select_for_update().filter(organisation=organisation, id__in=list(deduction_ids)))
    if not rows or len(rows) != len(set(str(i) for i in deduction_ids)):
        raise ValueError("One or more of these deductions was not found.")
    if any(r.status != WHTDeduction.WITHHELD for r in rows):
        raise ValueError("One or more of these deductions has already been paid over.")
    total = sum((Decimal(str(r.wht_amount)) for r in rows), ZERO)
    if total <= ZERO:
        raise ValueError("There is no tax to pay over on these deductions.")
    remittance = WHTRemittance.objects.create(
        organisation=organisation, remitted_on=remitted_on, reference=reference[:200], amount=total,
        method=method, notes=(notes or "")[:500], created_by=user)
    bank = AccountMappingService.resolve(organisation, "cash_account" if method == "cash" else "bank_account")
    entry = AccountingService.post_journal_entry(
        organisation, f"WHT remitted {reference}", remitted_on,
        [(wht_payable_account(organisation), total, ZERO), (bank, ZERO, total)],
        user, ref=f"WHTREM-{str(remittance.id)[:8].upper()}", source_type="wht_remittance",
        source_ref=str(remittance.id))
    remittance.journal_entry_id = str(entry.id)
    remittance.save(update_fields=["journal_entry_id", "updated_at"])
    for r in rows:
        r.status = WHTDeduction.REMITTED
        r.remittance = remittance
        r.save(update_fields=["status", "remittance", "updated_at"])
    return remittance
