"""
Store credit: money a customer has paid in advance and can spend later.

The rules (accountant and tax rulings, 0.4.3):

* The balance is NEVER typed. It is the sum of the customer's StoreCreditMovement
  rows. ``Customer.store_credit`` is only a cached copy of that sum, rewritten here
  under a row lock in the same transaction as the movement.
* Top-up       DR Cash/Bank/Gateway   CR 2050 Customer Deposits   (no VAT: VAT is due
                when the credit is spent)
* Spending     the sale entry debits 2050 for the credit used (apps.sales.ledger).
* Return of a store-credit sale: two steps, credit note against AR, then
               DR AR  CR 2050  (apps.sales.services.process_return).
* Cash-out of unused credit: DR 2050  CR 2060 (then the money is paid out like any
               refund). Needs a second person's approval.
* Opening balances: only from a documented customer-by-customer list
               (post_opening_balances / the post_store_credit_opening command):
               DR Opening balance equity  CR 2050. There is no screen for it.
* No expiry.

Every function that moves credit runs inside the caller's transaction (or opens
one), takes the customer row lock first, and re-reads the balance after the lock,
so two tills spending the last naira at the same moment cannot both succeed.
"""

import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.utils import round_money

from .models import Customer, StoreCreditMovement

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
MAX_TOPUP = Decimal("50000000")          # NGN 50m in one top-up: far above any real prepayment
TOPUP_METHODS = ("cash", "bank_transfer", "card")
CASH_OUT_METHODS = ("cash", "bank_transfer")


class StoreCreditError(ValueError):
    """A plain-words refusal the API shows as is."""


# ── balance ─────────────────────────────────────────────────────────────────

def balance_of(customer_id, organisation) -> Decimal:
    """The balance: the sum of the movements. Nothing else."""
    total = StoreCreditMovement.objects.filter(
        organisation=organisation, customer_id=customer_id,
    ).aggregate(t=Sum("amount"))["t"]
    return Decimal(str(total or 0))


def _lock_customer(customer_id, organisation) -> Customer:
    try:
        return Customer.objects.select_for_update().get(pk=customer_id, organisation=organisation)
    except Customer.DoesNotExist:
        raise StoreCreditError("Customer not found.")


def _next_receipt_number(organisation) -> str:
    """SC-0001, SC-0002 ... per business. The organisation row is locked first so
    two top-ups at once cannot take the same number (the unique constraint is the
    backstop)."""
    from apps.tenancy.models import Organisation
    Organisation.objects.select_for_update().get(pk=organisation.pk)
    # The biggest number so far, compared as a NUMBER: as text "SC-9999" sorts after "SC-10000".
    highest = 0
    for number in StoreCreditMovement.all_objects.filter(
            organisation=organisation, receipt_number__startswith="SC-").values_list("receipt_number", flat=True):
        try:
            highest = max(highest, int(number.split("-")[-1]))
        except (ValueError, IndexError):
            continue
    seq = highest + 1
    return f"SC-{seq:04d}"


@transaction.atomic
def _move(organisation, customer_id, kind, amount, *, actor=None, entry_date=None, invoice=None,
          receipt_number="", method="", bank_account=None, reference="", note="", source_ref="",
          till_session=None, allow_negative=False) -> StoreCreditMovement:
    """Add one movement under the customer lock and refresh the cached balance."""
    amount = round_money(Decimal(str(amount)))
    if amount == 0:
        raise StoreCreditError("The amount must be more than zero.")
    locked = _lock_customer(customer_id, organisation)
    current = balance_of(locked.pk, organisation)
    new_balance = current + amount
    if new_balance < 0 and not allow_negative:
        raise StoreCreditError(
            f"Cannot use {abs(amount)} of store credit: the customer only has {current}."
        )
    movement = StoreCreditMovement.objects.create(
        organisation=organisation, customer=locked, kind=kind, amount=amount, balance_after=new_balance,
        entry_date=entry_date or timezone.localdate(), receipt_number=receipt_number, method=method,
        bank_account=bank_account, reference=reference, note=note, invoice=invoice, source_ref=source_ref,
        recorded_by=actor, till_session=till_session,
    )
    Customer.objects.filter(pk=locked.pk, organisation=organisation).update(store_credit=new_balance)
    return movement


def _post(organisation, description, entry_date, lines, actor, ref, source_type, source_ref):
    from apps.accounting.services import AccountingService
    return AccountingService.post_journal_entry(
        organisation, description, entry_date, lines, actor,
        ref=ref, source_type=source_type, source_ref=source_ref,
    )


def _open_till(organisation, actor):
    from apps.sales.services import SaleService
    return SaleService._open_till_for(organisation, actor) if actor else None


def _audit(actor, organisation, customer, changes, request=None, action=None):
    try:
        from apps.core.models import AuditLog
        AuditLog.log(
            action=action or AuditLog.CREATE, user=actor, organisation=organisation,
            model_name="StoreCredit", object_id=str(customer.id), object_repr=str(customer),
            changes=changes, request=request,
        )
    except Exception:
        logger.debug("store credit audit log failed", exc_info=True)


# ── top-up ──────────────────────────────────────────────────────────────────

@transaction.atomic
def topup(organisation, customer, amount, method, *, actor, bank_account=None, reference="", note="",
          entry_date=None, request=None) -> StoreCreditMovement:
    """Take money from a customer into their store-credit balance.

    DR Cash / Bank (the tender, or the bank account named)   CR 2050 Customer Deposits.
    Returns the movement, which carries the receipt number (SC-0007).
    """
    from apps.accounting.models import AccountType
    from apps.accounting.services import AccountingService
    from apps.sales import ledger

    try:
        amount = round_money(Decimal(str(amount)))
    except Exception:
        raise StoreCreditError("Enter the amount as a number.")
    if amount <= 0:
        raise StoreCreditError("The amount must be more than zero.")
    if amount > MAX_TOPUP:
        raise StoreCreditError("That amount is too large for one top-up. Check it and try again.")
    if method not in TOPUP_METHODS:
        raise StoreCreditError("Choose how the customer paid: cash, bank transfer or card.")
    reference = (reference or "").strip()
    if method != "cash" and not reference:
        raise StoreCreditError("Enter the bank or card reference for this payment.")
    entry_date = entry_date or timezone.localdate()
    if entry_date > timezone.localdate():
        raise StoreCreditError("The date cannot be in the future.")
    if customer is None or customer.organisation_id != organisation.id:
        raise StoreCreditError("Customer not found.")
    if not customer.is_active:
        raise StoreCreditError("This customer is not active.")

    if bank_account is not None:
        if bank_account.organisation_id != organisation.id or not bank_account.is_active \
                or bank_account.account_type != AccountType.ASSET:
            raise StoreCreditError("Choose a bank or cash account from your own chart of accounts.")
        asset = bank_account
    else:
        asset = AccountingService.tender_asset_account(organisation, method)

    movement = _move(
        organisation, customer.pk, StoreCreditMovement.Kind.TOPUP, amount, actor=actor, entry_date=entry_date,
        receipt_number=_next_receipt_number(organisation), method=method, bank_account=bank_account,
        reference=reference, note=note,
        till_session=_open_till(organisation, actor) if method == "cash" and bank_account is None else None,
    )
    _post(
        organisation, f"Store credit {movement.receipt_number} - {customer.name}", entry_date,
        [(asset, amount, ZERO), (ledger.deposits_account(organisation), ZERO, amount)],
        actor, movement.receipt_number, "store_credit_topup", str(movement.id),
    )
    _audit(actor, organisation, customer, {
        "store_credit_topup": {"new": {
            "receipt": movement.receipt_number, "amount": str(amount), "method": method,
            "reference": reference, "balance_after": str(movement.balance_after)}},
    }, request=request)
    return movement


# ── spending, returning, voiding ────────────────────────────────────────────

def spend(organisation, customer, amount, invoice, actor, entry_date=None) -> StoreCreditMovement:
    """Credit used on a sale. The sale's own entry debits 2050; this is the sub-ledger line."""
    return _move(
        organisation, customer.pk, StoreCreditMovement.Kind.SPENT, -Decimal(str(amount)), actor=actor,
        entry_date=entry_date, invoice=invoice, source_ref=invoice.invoice_number,
    )


def restore_on_void(organisation, invoice, amount, actor) -> StoreCreditMovement:
    """Give back credit a voided sale had used (the void's mirror entry credits 2050)."""
    return _move(
        organisation, invoice.customer_id, StoreCreditMovement.Kind.VOID_RESTORED, Decimal(str(amount)),
        actor=actor, invoice=invoice, source_ref=invoice.invoice_number,
    )


def credit_from_return(organisation, invoice, sale_return, amount, actor, entry_date=None) -> StoreCreditMovement:
    """Refund of a return placed on the customer's store credit.

    Step 2 of the two-step entry the accountant asked for (step 1 is the credit note,
    which credits AR): DR Accounts Receivable  CR 2050 Customer Deposits."""
    from apps.sales import ledger

    amount = round_money(Decimal(str(amount)))
    if not invoice.customer_id:
        raise StoreCreditError("Store credit needs a named customer.")
    movement = _move(
        organisation, invoice.customer_id, StoreCreditMovement.Kind.RETURNED, amount, actor=actor,
        entry_date=entry_date, invoice=invoice, source_ref=sale_return.return_number,
    )
    _post(
        organisation, f"Return {sale_return.return_number} to store credit", entry_date or timezone.localdate(),
        [(ledger._ar(organisation, invoice), amount, ZERO), (ledger.deposits_account(organisation), ZERO, amount)],
        actor, sale_return.return_number, "store_credit_return", str(sale_return.id),
    )
    return movement


def cash_out_to_payable(organisation, customer, amount, actor, request_id="", entry_date=None,
                        method="", till_session=None) -> StoreCreditMovement:
    """Unused credit leaves the balance: DR 2050  CR 2060 (the payout comes next)."""
    from apps.accounting.foundation_accounts import customer_refunds_payable_account
    from apps.sales import ledger

    amount = round_money(Decimal(str(amount)))
    movement = _move(
        organisation, customer.pk, StoreCreditMovement.Kind.CASH_OUT, -amount, actor=actor,
        entry_date=entry_date, source_ref=str(request_id), method=method, till_session=till_session,
    )
    _post(
        organisation, f"Store credit cash-out - {customer.name}", entry_date or timezone.localdate(),
        [(ledger.deposits_account(organisation), amount, ZERO), (customer_refunds_payable_account(organisation), ZERO, amount)],
        actor, f"SC-OUT-{str(movement.id)[:8]}", "store_credit_cash_out", str(movement.id),
    )
    return movement


# ── opening balances (documented entry only, no screen) ─────────────────────

@transaction.atomic
def post_opening_balances(organisation, rows, *, actor, entry_date, document_ref):
    """The only way to start a customer with credit: a signed, customer-by-customer
    list. rows: [{"customer_id" or "customer_code", "amount"}]. One balanced entry
    DR Opening balance equity, CR 2050 for the total, plus one movement per customer.
    document_ref names the signed list (it is stored on every movement)."""
    from apps.accounting.foundation_accounts import opening_balance_equity_account
    from apps.sales import ledger

    if not document_ref or not str(document_ref).strip():
        raise StoreCreditError("Name the signed list this opening entry comes from.")
    if not rows:
        raise StoreCreditError("The list is empty.")
    total = ZERO
    prepared = []
    for r in rows:
        qs = Customer.objects.filter(organisation=organisation)
        cust = qs.filter(pk=r["customer_id"]).first() if r.get("customer_id") else qs.filter(code=r.get("customer_code")).first()
        if cust is None:
            raise StoreCreditError(f"Customer not found: {r.get('customer_id') or r.get('customer_code')}")
        amt = round_money(Decimal(str(r["amount"])))
        if amt <= 0:
            raise StoreCreditError(f"The amount for {cust.name} must be more than zero.")
        prepared.append((cust, amt))
        total += amt
    entry = _post(
        organisation, f"Opening store credit ({document_ref})", entry_date,
        [(opening_balance_equity_account(organisation), total, ZERO), (ledger.deposits_account(organisation), ZERO, total)],
        actor, str(document_ref)[:50], "store_credit_opening", str(document_ref)[:100],
    )
    for cust, amt in prepared:
        _move(organisation, cust.pk, StoreCreditMovement.Kind.OPENING, amt, actor=actor, entry_date=entry_date,
              source_ref=str(document_ref)[:100], note="Opening balance from signed list")
    return entry


# ── checks ──────────────────────────────────────────────────────────────────

def customer_drift(organisation):
    """Customers whose cached Customer.store_credit differs from the sum of their movements."""
    sums = {
        row["customer_id"]: Decimal(str(row["t"] or 0))
        for row in StoreCreditMovement.objects.filter(organisation=organisation)
        .values("customer_id").annotate(t=Sum("amount"))
    }
    out = []
    from django.db.models import Q
    suspects = Customer.all_objects.filter(organisation=organisation).filter(
        Q(id__in=list(sums.keys())) | ~Q(store_credit=0)).only("id", "name", "store_credit")
    for c in suspects:
        expected = sums.get(c.id, ZERO)
        if round_money(Decimal(str(c.store_credit))) != round_money(expected):
            out.append({"customer_id": str(c.id), "name": c.name,
                        "cached": Decimal(str(c.store_credit)), "movements": expected})
    return out


def held_for_undelivered_sales(organisation) -> Decimal:
    """What 2050 holds besides customers' store credit: the undelivered part of
    fulfil-later invoices and deposits on proformas. Computed from the invoices, so
    the check below compares like with like."""
    from apps.sales import ledger
    from apps.sales.models import Invoice

    held = ZERO
    for inv in Invoice.objects.filter(organisation=organisation, is_deferred=True, fulfilled_at__isnull=True) \
            .exclude(status__in=("voided", "draft", "proforma")):
        if not ledger.has_entry(inv, "sale_deferred"):
            continue
        tax = Decimal(str(inv.tax_amount or 0)) if ledger.vat_now(inv) else ZERO
        held += Decimal(str(inv.total_amount)) - tax - Decimal(str(inv.credit_applied or 0))
    for inv in Invoice.objects.filter(organisation=organisation, status="proforma"):
        _g, net, _v = ledger.prior_deposits(inv)
        held += net
    return held


def deposits_reconciliation(organisation) -> dict:
    """Customers' store-credit balances (+ money held for undelivered sales) against
    the GL balance of 2050. A non-zero variance means the sub-ledger and the books
    have drifted apart."""
    from apps.accounting.services import AccountingService
    from apps.sales import ledger

    acct = ledger.deposits_account(organisation)
    control = AccountingService._ledger_balance(acct)
    credits = StoreCreditMovement.objects.filter(organisation=organisation).aggregate(t=Sum("amount"))["t"] or ZERO
    subledger = Decimal(str(credits)) + held_for_undelivered_sales(organisation)
    variance = Decimal(str(control)) - subledger
    return {
        "name": "Customer Deposits (store credit + held for undelivered sales)",
        "control": Decimal(str(control)),
        "subledger": subledger,
        "variance": variance,
        "reconciled": abs(variance) < Decimal("0.01"),
        "store_credit_total": Decimal(str(credits)),
        "drift": customer_drift(organisation),
    }


# ── reading ─────────────────────────────────────────────────────────────────

def receipt_data(movement: StoreCreditMovement) -> dict:
    """Everything the SC receipt (A4 and 80mm) prints."""
    from apps.tenancy.models import Organisation
    org = Organisation.objects.get(pk=movement.organisation_id)
    customer = movement.customer
    return {
        "receipt_number": movement.receipt_number,
        "date": movement.entry_date.isoformat(),
        "business_name": org.name,
        "customer_name": customer.name,
        "customer_code": customer.code,
        "customer_phone": customer.phone,
        "amount": str(round_money(movement.amount)),
        "method": movement.method,
        "reference": movement.reference,
        "note": movement.note,
        "balance_after": str(round_money(movement.balance_after)),
        "recorded_by": (
            f"{movement.recorded_by.first_name} {movement.recorded_by.last_name}".strip() or movement.recorded_by.email
        ) if movement.recorded_by else "",
        "currency": getattr(org, "currency", "NGN") or "NGN",
    }
