"""
Input VAT on supplier bills: the ONE rule that decides, line by line, whether the VAT on a
bill is claimable (goes to the Input VAT account) or is part of the cost of what was bought
(added to that line's own cost account: inventory, expense or fixed asset).

Both the bill journal (apps/accounting/services.py post_bill_approved_journal) and the VAT
worksheet (apps/tax/vat.py) call this module, so "counted / not counted by Audity" is always
exactly what the books say. Rules (tax and accountant rulings, 2026-11-25):

* Claimable only when ALL hold: the business is VAT registered, the line carries VAT that was
  charged by a supplier we can rely on, and nobody marked the line "not claimable".
* Supplier VAT status:
    - 'yes'  (registered)   -> relied on.
    - 'no'   (not registered) but VAT is shown -> that VAT is not valid input VAT. The whole
                              amount is cost. A warning is raised.
    - 'unknown'             -> the existing conservative rule: counted only when the bill
                              carries the supplier tax ID AND the supplier invoice reference.
                              Marking the supplier 'yes' or 'no' is the manual override.
* A line can be marked claimable or not claimable by hand, with a reason code. A hand-made
  "claimable" can switch off the bill's old whole-bill "not claimable"/exempt flag, but it can
  never get past a supplier that is not VAT registered.
* The business's mixed-use "input VAT share %" is NOT applied here. The ledger books the full
  claimable VAT to Input VAT; the share % is applied on the worksheet only (shown there as
  "not apportioned").
* Entertainment and motor-vehicle blocks are NOT applied automatically (no such block was found
  in the Act; the outside adviser decides). They exist only as reasons a person can pick.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

ZERO = Decimal("0")
TWO_PLACES = Decimal("0.01")

# code -> plain label. The UI offers the first group when a person marks a line "not claimable".
USER_REASONS = {
    "private_use": "Private or non-business use",
    "entertainment": "Entertainment and hospitality",
    "motor_vehicle": "Passenger motor vehicles",
    "exempt": "Exempt purchase",
    "no_valid_invoice": "No valid VAT invoice from the supplier",
    "other": "Other",
}
# Reasons the system sets itself.
SYSTEM_REASONS = {
    "business_not_registered": "Your business is not marked as registered for VAT",
    "supplier_not_registered": "Supplier is not VAT registered",
    "supplier_unverified": "Supplier VAT status not confirmed",
    "no_vat": "No VAT on this line",
}
REASON_LABELS = {**USER_REASONS, **SYSTEM_REASONS}
# Lines with one of these reasons carry no VAT at all, so they take no share of a bill-level VAT figure.
NO_VAT_REASONS = {"exempt", "no_vat"}


def q2(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def standard_vat_rate(organisation) -> Decimal:
    """The highest VAT rate the business has set up (its standard rate), or 7.5 when it has none."""
    from django.conf import settings
    from .models import TaxClass
    top = (TaxClass.objects.filter(organisation=organisation, is_deleted=False)
           .order_by("-rate").values_list("rate", flat=True).first())
    return Decimal(str(top)) if top else Decimal(str(getattr(settings, "STANDARD_VAT_RATE", "7.5")))


def check_typed_vat(organisation, vat_amount, line_value, reason="", *, user=None, where="bill", object_id=""):
    """Input VAT somebody typed in must not be more than the standard rate on the line, plus a small
    allowance (the larger of NGN 1 or 1 percent), unless they say why. Raises a 400 when it is too high
    and no reason is given; writes the excess and the reason to the audit log when one is.
    `line_value` is the line before VAT."""
    from rest_framework.exceptions import ValidationError
    vat = Decimal(str(vat_amount))
    allowed = q2(Decimal(str(line_value)) * standard_vat_rate(organisation) / Decimal("100"))
    if vat <= allowed + max(Decimal("1.00"), q2(allowed * Decimal("0.01"))):
        return False
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise ValidationError({"items": (
            f"The VAT on a line ({vat:,.2f}) is more than the standard rate allows ({allowed:,.2f}). "
            "Check the figure, or say why it is higher.")})
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=AuditLog.UPDATE, user=user, organisation=organisation, model_name=where.title(),
            object_id=str(object_id), object_repr="Input VAT above the standard rate, reason given",
            changes={"vat_amount": {"old": str(allowed), "new": str(q2(vat))}, "reason": {"old": "", "new": reason[:200]}})
    except Exception:    # the log must not undo the bill, but the reason is also kept nowhere else
        import logging
        logging.getLogger(__name__).warning("audit of above-standard input VAT failed", exc_info=True)
    return True


def _d(value) -> Decimal:
    return Decimal(str(value)) if value is not None else ZERO


@dataclass
class Verdict:
    claimable: bool
    code: str          # reason code ('' when claimable and nothing to say)
    text: str          # plain sentence for the worksheet
    confirmation: str  # 'confirmed' | 'unconfirmed' | 'user' | 'n/a'


def supplier_verdict(supplier, reference="") -> Verdict:
    """Is the VAT charged by this supplier on this bill one we can rely on?"""
    status = getattr(supplier, "vat_registered", "unknown") if supplier else "unknown"
    tin = ((supplier.tax_id if supplier else "") or "").strip()
    if status == "no":
        return Verdict(False, "supplier_not_registered", "Supplier is not VAT registered", "confirmed")
    if status == "yes":
        return Verdict(True, "", "", "confirmed")
    # Not known. A TIN does not prove VAT registration; s.152 asks for a VAT invoice that carries the
    # supplier tax ID. So count it only when the bill carries the supplier tax ID AND the supplier
    # invoice reference. Otherwise it is NOT counted until someone checks.
    ref = (reference or "").strip()
    if tin and ref:
        return Verdict(True, "", "Supplier VAT status not confirmed; counted because the bill shows VAT with "
                       "the supplier tax ID and invoice reference", "unconfirmed")
    missing = " and ".join(x for x, ok in (("the supplier tax ID", bool(tin)),
                                            ("the supplier invoice reference", bool(ref))) if not ok)
    return Verdict(False, "supplier_unverified",
                   "Not counted until checked: supplier VAT status not known and the bill lacks " + missing,
                   "unconfirmed")


def decide(registered, supplier, *, reference="", bill_treatment="standard", bill_reason="",
           line_claimable: Optional[bool] = None, line_reason="") -> Verdict:
    """One decision for one bill line (or a whole legacy bill that has no lines)."""
    if not registered:
        return Verdict(False, "business_not_registered", "Your business is not marked as registered for VAT", "n/a")
    if line_claimable is False:
        code = line_reason or "other"
        return Verdict(False, code, "Not claimable: " + REASON_LABELS.get(code, code), "user")
    if line_claimable is None:
        if bill_reason:
            return Verdict(False, bill_reason, "Not claimable: " + REASON_LABELS.get(bill_reason, bill_reason), "user")
        if bill_treatment == "exempt":
            return Verdict(False, "exempt", "Exempt purchase: VAT cannot be claimed back", "n/a")
    return supplier_verdict(supplier, reference)


# ─── Splitting a bill ────────────────────────────────────────────────────────

def line_vat_amounts(bill, items) -> list:
    """The VAT of each line, as a list of Decimals in the same order as ``items``.

    A line that carries its own ``vat_amount`` is used as it is. When no line does (older bills,
    and bills keyed with one VAT figure on the header), the header VAT is spread over the lines in
    proportion to their value, skipping lines marked exempt or "no VAT"; the last line takes the
    rounding so the lines always add up to the header figure."""
    items = list(items)
    own = [q2(_d(getattr(it, "vat_amount", 0))) for it in items]
    if any(v > ZERO for v in own):
        return own
    header = q2(_d(bill.tax_amount))
    if not items or header <= ZERO:
        return [ZERO for _ in items]
    eligible = [i for i, it in enumerate(items)
                if getattr(it, "vat_reason", "") not in NO_VAT_REASONS] or list(range(len(items)))
    base = sum((_d(items[i].line_total) for i in eligible), ZERO)
    out = [ZERO for _ in items]
    if base <= ZERO:
        out[eligible[-1]] = header
        return out
    running = ZERO
    for pos, i in enumerate(eligible):
        if pos == len(eligible) - 1:
            out[i] = header - running
        else:
            out[i] = q2(header * _d(items[i].line_total) / base)
            running += out[i]
    return out


@dataclass
class LineSplit:
    item: object            # the BillItem (None for a bill with no lines)
    vat: Decimal
    claimable: Decimal      # to Input VAT
    to_cost: Decimal        # added to the line's own cost
    code: str
    text: str
    confirmation: str


def split_bill(organisation, bill, items=None) -> list:
    """Per-line split of the bill's VAT, using today's supplier/business status.

    A bill with no lines at all is treated as one line carrying the header VAT."""
    items = list(bill.items.all()) if items is None else list(items)
    registered = bool(organisation.charges_vat)
    supplier = bill.supplier
    out = []
    if not items:
        v = q2(_d(bill.tax_amount))
        d = decide(registered, supplier, reference=bill.reference, bill_treatment=bill.vat_treatment,
                   bill_reason=bill.vat_not_claimable_reason)
        out.append(LineSplit(None, v, v if d.claimable else ZERO, ZERO if d.claimable else v,
                             d.code, d.text, d.confirmation))
        return out
    for it, v in zip(items, line_vat_amounts(bill, items)):
        d = decide(registered, supplier, reference=bill.reference, bill_treatment=bill.vat_treatment,
                   bill_reason=bill.vat_not_claimable_reason,
                   line_claimable=getattr(it, "vat_claimable", None), line_reason=getattr(it, "vat_reason", ""))
        out.append(LineSplit(it, v, v if d.claimable else ZERO, ZERO if d.claimable else v,
                             d.code, d.text, d.confirmation))
    return out


def persist_split(bill, splits):
    """Store the final decision on each line (what the journal just booked) and mark the bill
    as booked with a split. A bill with no lines has nowhere to store it: it is left to be read
    live from the bill's own VAT figure."""
    rows = [sp for sp in splits if sp.item is not None]
    if not rows:
        return
    for sp in rows:
        it = sp.item
        it.vat_amount = sp.vat if not it.vat_amount else it.vat_amount
        it.vat_claimed = sp.claimable
        it.vat_to_cost = sp.to_cost
        it.vat_decision_code = sp.code if sp.to_cost > ZERO else ""
        it.vat_decision_text = (sp.text or "")[:300]
        it.save(update_fields=["vat_amount", "vat_claimed", "vat_to_cost", "vat_decision_code",
                               "vat_decision_text", "updated_at"])
    bill.vat_split_booked = True
    bill.save(update_fields=["vat_split_booked", "updated_at"])


def booked_split(bill) -> Optional[list]:
    """The split that was actually booked to the ledger (stored on the lines when the bill
    journal posted), or None when the bill has not been booked with a split."""
    if not getattr(bill, "vat_split_booked", False):
        return None
    out = []
    for it in bill.items.all():
        v = q2(_d(it.vat_claimed) + _d(it.vat_to_cost))
        out.append(LineSplit(it, v, q2(_d(it.vat_claimed)), q2(_d(it.vat_to_cost)),
                             it.vat_decision_code or "", it.vat_decision_text or "", "booked"))
    return out


def claim_ratio(organisation, bill) -> Decimal:
    """Share (0..1) of this bill's VAT that was claimable. Used to reverse VAT on a purchase
    return the same way the bill booked it."""
    rows = booked_split(bill) or split_bill(organisation, bill)
    total = sum((r.vat for r in rows), ZERO)
    if total <= ZERO:
        return Decimal("1")
    return sum((r.claimable for r in rows), ZERO) / total


COUNTED_STATUSES = ["approved", "paid", "partially_paid", "overdue"]


def po_claim_info(organisation, po) -> dict:
    """How the bills for this purchase order booked their VAT: {ratio, bills, why}.

    ratio = claimable share (0..1) of the VAT on the bills that were COUNTED (approved or later, or a
    received bill the ledger booked with a split). A bill that was never counted claimed nothing, so a
    return against it takes nothing out. With no bill at all (goods received, not invoiced) the
    supplier rule decides, with no invoice reference."""
    from apps.bills.models import Bill
    all_bills = list(Bill.objects.filter(organisation=organisation, source_purchase_order=po)
                     .exclude(status__in=["draft", "voided"]).select_related("supplier").prefetch_related("items"))
    if not all_bills:
        d = decide(bool(organisation.charges_vat), po.supplier)
        return {"ratio": Decimal("1") if d.claimable else ZERO, "bills": [], "why": d.text if not d.claimable else ""}
    vat = claim = ZERO
    why = ""
    for b in all_bills:
        counted = b.status in COUNTED_STATUSES or (b.status == "received" and b.vat_split_booked)
        if not counted:
            why = why or "Original bill VAT was not claimed (bill status: %s)" % b.status
            continue
        rows = booked_split(b) or split_bill(organisation, b)
        vat += sum((r.vat for r in rows), ZERO)
        claim += sum((r.claimable for r in rows), ZERO)
        for r in rows:
            if r.to_cost > ZERO and not why:
                why = r.text or ("Not claimable: " + REASON_LABELS.get(r.code, r.code))
    return {"ratio": (claim / vat) if vat > ZERO else ZERO, "bills": [b.bill_number for b in all_bills], "why": why}


def po_claim_ratio(organisation, po) -> Decimal:
    return po_claim_info(organisation, po)["ratio"]
