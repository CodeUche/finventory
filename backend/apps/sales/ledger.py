"""
Ledger postings for sales invoices.

One place that decides what a sale does to the books. Every function here
RAISES when the journal cannot be posted (locked period, missing account,
imbalance): the callers run inside a database transaction, so a failed journal
rolls the whole sale / payment / fulfilment back instead of leaving stock or
money moved with nothing in the ledger.

The entries an invoice can own (source_type, source_ref):

  sale           invoice.id    The sale itself. Fulfil-now: DR Cash/Bank (paid
                               at the till) + DR AR (rest) + DR Customer
                               Deposits (store credit used); CR Revenue, CR VAT,
                               DR COGS / CR Inventory. Fulfil-later: posted at
                               delivery (dated the delivery day): DR Customer
                               Deposits, CR Revenue (+ VAT if VAT is due on
                               delivery), COGS / Inventory.
  sale_deferred  invoice.id    Fulfil-later invoice at the moment it is raised:
                               DR Cash/Bank/AR/store credit as above, CR
                               Customer Deposits (the undelivered sale), CR VAT.
  sale_receipt   payment.id    A later payment on an invoice: DR Cash/Bank, CR AR.
  sale_deposit   payment.id    A payment on a PROFORMA (a deposit): DR Cash/Bank,
                               CR Customer Deposits (net) and CR VAT output.

Cash is therefore debited exactly once per payment, and Accounts Receivable
always equals what customers still owe.
"""

import logging
from decimal import Decimal

from apps.core.utils import round_money

from . import cash_handling, rules

logger = logging.getLogger(__name__)
Z = Decimal("0")

SALE_SOURCES = ("sale", "sale_deferred")
# "deposit_refund" is what a part-refund of money held actually posts (a "sale_refund" entry
# is never posted by anything). It must count here so a later void reverses it with the rest.
PAYMENT_SOURCES = ("sale_receipt", "sale_deposit", "sale_refund", "deposit_refund", "credit_payment",
                   "gateway_payment")


# ── accounts ────────────────────────────────────────────────────────────────

def deposits_account(organisation):
    """Customer Deposits (2050): money held for goods not yet delivered, plus
    customers' store credit. Created if an older organisation lacks it."""
    from apps.accounting.models import Account, AccountType, normal_balance_for_type

    # get_or_create rides the unique (organisation, code) constraint: two first
    # sales at the same moment cannot make two 2050 accounts.
    acct, _ = Account.objects.get_or_create(
        organisation=organisation, code="2050",
        defaults=dict(
            name="Customer Deposits",
            account_type=AccountType.LIABILITY, account_group="Liability",
            normal_balance=normal_balance_for_type(AccountType.LIABILITY), is_system=True,
        ),
    )
    return acct


def _ar(organisation, invoice):
    from apps.accounting.services import AccountingService
    return AccountingService._resolve_party_account(
        organisation, invoice.customer, "receivable_account", "accounts_receivable", "1100")


def _post(organisation, description, entry_date, lines, user, ref, source_type, source_ref):
    from apps.accounting.services import AccountingService
    return AccountingService.post_journal_entry(
        organisation, description, entry_date, lines, user,
        ref=ref, source_type=source_type, source_ref=source_ref,
    )


# ── what an invoice already owns ────────────────────────────────────────────

def _payment_ids(invoice):
    from .models import SalePayment
    return [str(pk) for pk in SalePayment.objects.filter(invoice=invoice).values_list("id", flat=True)]


def _old_credit_receipt_refs(invoice):
    """Receipts for credit invoices taken before payments carried their own
    entry: the credit service posted them under CRPAY-<credit transaction id>,
    and described them "Credit payment – <invoice number>"."""
    if not invoice.customer_id:
        return []
    from apps.credits.models import CreditTransaction
    ids = CreditTransaction.objects.filter(
        organisation=invoice.organisation, customer_id=invoice.customer_id,
        transaction_type=CreditTransaction.TransactionType.CREDIT,
        description=f"Credit payment \u2013 {invoice.invoice_number}",
    ).values_list("id", flat=True)
    return [f"CRPAY-{pk}" for pk in ids]


def invoice_entries(invoice, live_only=False):
    """Every journal entry that belongs to this invoice, including receipts
    posted the old way (CRPAY-* credit receipts, gateway_payment entries) and
    re-posted sale entries (source_ref "<id>:rN"). live_only drops entries that
    already have a reversal."""
    from django.db.models import Q
    from apps.accounting.models import JournalEntry

    q = (
        Q(source_type__in=SALE_SOURCES, source_ref__startswith=str(invoice.id))
        | Q(source_type__in=PAYMENT_SOURCES, source_ref__in=_payment_ids(invoice))
    )
    old = _old_credit_receipt_refs(invoice)
    if old:
        q |= Q(source_type="credit_payment", source_ref__in=old)
    entries = list(JournalEntry.objects.filter(q, organisation=invoice.organisation).order_by("created_at"))
    if live_only and entries:
        reversed_ids = set(JournalEntry.objects.filter(
            organisation=invoice.organisation, source_type="reversal",
            source_ref__in=[str(e.id) for e in entries],
        ).values_list("source_ref", flat=True))
        entries = [e for e in entries if str(e.id) not in reversed_ids]
    return entries


def has_entry(invoice, source_type):
    from apps.accounting.models import JournalEntry
    return JournalEntry.objects.filter(
        organisation=invoice.organisation, source_type=source_type,
        source_ref__startswith=str(invoice.id),
    ).exists()


def vat_now(invoice):
    """True when this invoice's VAT is booked when it is raised / paid (rather
    than at delivery). Reads the stamp put on the invoice when it was raised;
    an older, unstamped invoice follows the current setting."""
    stamp = getattr(invoice, "vat_timing", None)
    if stamp in (rules.VAT_TIMING_INVOICE, rules.VAT_TIMING_DELIVERY):
        return stamp == rules.VAT_TIMING_INVOICE
    return rules.vat_due_at_invoice()


def is_new_style_deferred(invoice):
    """A fulfil-later invoice whose raising was already booked (sale_deferred)."""
    return bool(invoice.is_deferred) and has_entry(invoice, "sale_deferred")


def prior_deposits(invoice):
    """(gross, net, vat) of deposits already received against this invoice while
    it was still a proforma."""
    from apps.accounting.models import JournalEntry, JournalLine
    from apps.accounting.services import AccountMappingService

    ids = _payment_ids(invoice)
    entries = JournalEntry.objects.filter(
        organisation=invoice.organisation, source_type="sale_deposit", source_ref__in=ids)
    if not entries.exists():
        return Z, Z, Z
    dep = deposits_account(invoice.organisation)
    try:
        vat = AccountMappingService.resolve(invoice.organisation, "vat_output_account")
    except Exception:
        vat = None
    net = vat_amt = gross = Z
    for ln in JournalLine.objects.filter(journal_entry__in=entries):
        gross += ln.debit
        if ln.account_id == dep.id:
            net += ln.credit
        elif vat is not None and ln.account_id == vat.id:
            vat_amt += ln.credit
    return gross, net, vat_amt


def _payments_in_sale_entry(invoice):
    """Payments whose cash belongs in the sale entry itself: those folded in
    when the sale was created, plus any payment nobody has journalled yet (an
    invoice raised before these rules, or a sale entry being re-posted after a
    failure). A payment that already has its own receipt entry, or that the
    restaurant till journalled itself, is never counted twice. Credit-method
    invoices never fold payments in: their receipts always post separately."""
    from apps.accounting.models import JournalEntry
    from .models import SalePayment

    if invoice.payment_method == "credit":
        return []
    pays = list(SalePayment.objects.filter(invoice=invoice, amount__gt=0))
    posted = set(JournalEntry.objects.filter(
        organisation=invoice.organisation, source_type__in=PAYMENT_SOURCES,
        source_ref__in=[str(p.id) for p in pays],
    ).values_list("source_ref", flat=True))
    return [
        p for p in pays
        if p.in_sale_journal
        or (str(p.id) not in posted and not (p.reference or "").startswith("POS "))
    ]


# ── building blocks ─────────────────────────────────────────────────────────

def delivery_account(organisation):
    """Where a delivery charge is booked, on the sale and again when it is refunded: the
    Delivery Income account (4090 by default; the shipping_income_account mapping). An
    organisation with no such account at all keeps delivery in plain revenue."""
    from apps.accounting.exceptions import GLAccountNotConfigured
    from apps.accounting.foundation_accounts import delivery_income_account
    from apps.accounting.services import AccountMappingService
    try:
        return delivery_income_account(organisation)
    except GLAccountNotConfigured:
        return AccountMappingService.resolve(organisation, "revenue_account")


def _credit_side(organisation, invoice, items, with_vat, vat_amount):
    """Revenue (+ shipping income, + VAT) credit lines, exactly as before: one
    revenue line by default, per-account buckets when a product overrides its
    Sales account."""
    from apps.accounting.services import AccountMappingService

    total = Decimal(str(invoice.total_amount))
    tax = Decimal(str(invoice.tax_amount or 0))
    shipping = Decimal(str(invoice.shipping_amount or 0))
    revenue_default = AccountMappingService.resolve(organisation, "revenue_account")
    shipping_acct = AccountMappingService.get_or_create_mapping(organisation).shipping_income_account \
        or revenue_default
    item_class_defaults = AccountMappingService.get_item_class_defaults(organisation)

    def class_default(product, role):
        row = item_class_defaults.get(product.product_type)
        return getattr(row, role, None) if row else None

    has_override = any(
        i.product.sales_account_id or i.product.cogs_account_id or i.product.wages_account_id
        or class_default(i.product, "sales_account") or class_default(i.product, "cogs_account")
        or class_default(i.product, "wages_account")
        for i in items
    )
    lines = []
    if not has_override:
        revenue = total - tax
        if shipping != Z and shipping_acct.id != revenue_default.id:
            lines.append((revenue_default, Z, revenue - shipping))
            lines.append((shipping_acct, Z, shipping))
        else:
            lines.append((revenue_default, Z, revenue))
    else:
        buckets = {}
        if shipping != Z:
            buckets[shipping_acct.id] = [shipping_acct, shipping]
        for i in items:
            amt = Decimal(str(i.line_total or 0)) - Decimal(str(i.tax_amount or 0))
            if amt == 0:
                continue
            acct = i.product.sales_account or class_default(i.product, "sales_account") or revenue_default
            slot = buckets.setdefault(acct.id, [acct, Z])
            slot[1] += amt
        for acct, amt in buckets.values():
            if amt != 0:
                lines.append((acct, Z, amt))
    if with_vat and vat_amount > Z:
        lines.append((AccountMappingService.resolve(organisation, "vat_output_account"), Z, vat_amount))
    return lines


def _cogs_lines(organisation, items):
    """COGS / Inventory lines. A missing account raises -- COGS used to be
    silently dropped, leaving profit overstated with no warning."""
    from apps.accounting.services import AccountMappingService

    lines = []
    cogs_total = sum((Decimal(str(i.cost_of_goods or 0)) for i in items), Z)
    if cogs_total <= Z:
        return lines
    item_class_defaults = AccountMappingService.get_item_class_defaults(organisation)

    def class_default(product, role):
        row = item_class_defaults.get(product.product_type)
        return getattr(row, role, None) if row else None

    has_override = any(
        i.product.sales_account_id or i.product.cogs_account_id or i.product.wages_account_id
        or class_default(i.product, "sales_account") or class_default(i.product, "cogs_account")
        or class_default(i.product, "wages_account")
        for i in items
    )
    cogs_default = AccountMappingService.resolve(organisation, "cogs_account")
    inv_default = AccountMappingService.resolve(organisation, "inventory_account")
    if not has_override:
        lines.append((cogs_default, cogs_total, Z))
        lines.append((inv_default, Z, cogs_total))
        return lines
    debit_buckets, credit_buckets = {}, {}
    for i in items:
        amt = Decimal(str(i.cost_of_goods or 0))
        if amt == 0:
            continue
        product = i.product
        if product.product_type == "service" and (
            product.wages_account_id or class_default(product, "wages_account")
        ):
            debit_acct = product.wages_account or class_default(product, "wages_account")
        else:
            debit_acct = product.cogs_account or class_default(product, "cogs_account") or cogs_default
        credit_acct = product.inventory_account or class_default(product, "inventory_account") or inv_default
        debit_buckets.setdefault(debit_acct.id, [debit_acct, Z])[1] += amt
        credit_buckets.setdefault(credit_acct.id, [credit_acct, Z])[1] += amt
    for acct, amt in debit_buckets.values():
        if amt != 0:
            lines.append((acct, amt, Z))
    for acct, amt in credit_buckets.values():
        if amt != 0:
            lines.append((acct, Z, amt))
    return lines


def _items(invoice):
    return list(invoice.items.select_related(
        "product__sales_account", "product__cogs_account", "product__wages_account",
    ).all())


# ── postings ────────────────────────────────────────────────────────────────

def post_sale_entry(organisation, invoice, user=None, mode="full", entry_date=None, revision=0):
    """
    mode "full"        the sale is delivered now (or an old fulfil-later invoice
                       being delivered): the whole sale in one entry.
    mode "deferred"    a fulfil-later invoice being raised: nothing is earned yet.
    mode "fulfilment"  delivery of an invoice raised in "deferred" mode.
    """
    from apps.accounting.services import AccountingService

    source_ref = str(invoice.id) + (f":r{revision}" if revision else "")
    total = Decimal(str(invoice.total_amount))
    tax = Decimal(str(invoice.tax_amount or 0))
    credit_used = Decimal(str(invoice.credit_applied or 0))
    items = _items(invoice)
    vat_timing_now = vat_now(invoice)
    deposits = deposits_account(organisation)
    lines = []

    if mode == "fulfilment":
        lines.append((deposits, total - (tax if vat_timing_now else Z), Z))
        lines += _credit_side(organisation, invoice, items, with_vat=not vat_timing_now, vat_amount=tax)
        lines += _cogs_lines(organisation, items)
        date = entry_date or invoice.issue_date
        return _post(organisation, f"Delivery {invoice.invoice_number}", date, lines, user,
                     invoice.invoice_number, "sale", source_ref)

    prior_gross, prior_net, prior_vat = prior_deposits(invoice)

    # debit side: what was paid at the till, what is owed, store credit used
    paid_by_account = {}
    paid_total = Z
    wht_total = Z
    for p in _payments_in_sale_entry(invoice):
        acct = cash_handling.receipt_account(organisation, p)
        # tax the customer withheld from this payment: the cash that arrived is the
        # net; the withheld tax is a receivable (WHT Receivable) until the certificate comes
        wht = Decimal(str(p.wht_amount or 0))
        slot = paid_by_account.setdefault(acct.id, [acct, Z])
        slot[1] += Decimal(str(p.amount)) - wht
        wht_total += wht
        paid_total += Decimal(str(p.amount))
    for acct, amt in paid_by_account.values():
        if amt != Z:
            lines.append((acct, amt, Z))
    if wht_total > Z:
        from apps.accounting.foundation_accounts import wht_receivable_account
        lines.append((wht_receivable_account(organisation), wht_total, Z))
    if credit_used > Z:
        lines.append((deposits, credit_used, Z))
    ar_amount = total - credit_used - paid_total - prior_gross
    if ar_amount > Z:
        lines.append((_ar(organisation, invoice), ar_amount, Z))

    if mode == "deferred":
        held = total - (tax if vat_timing_now else Z) - prior_net
        lines.append((deposits, Z, held))
        if vat_timing_now and tax - prior_vat > Z:
            from apps.accounting.services import AccountMappingService
            lines.append((AccountMappingService.resolve(organisation, "vat_output_account"),
                          Z, tax - prior_vat))
        return _post(organisation, f"Sale (to be delivered) {invoice.invoice_number}",
                     entry_date or invoice.issue_date, lines, user,
                     invoice.invoice_number, "sale_deferred", source_ref)

    # mode == "full"
    if prior_net > Z:
        lines.append((deposits, prior_net, Z))          # deposit becomes revenue
    lines += _credit_side(organisation, invoice, items, with_vat=True, vat_amount=tax - prior_vat)
    lines += _cogs_lines(organisation, items)
    return _post(organisation, f"Sale {invoice.invoice_number}", entry_date or invoice.issue_date,
                 lines, user, invoice.invoice_number, "sale", source_ref)


def post_receipt_entry(organisation, invoice, payment, user=None, entry_date=None):
    """A payment received after the sale was raised (or a deposit on a proforma).

    The cash goes where the money really is: Cash / Bank, Undeposited funds for a
    cheque, Gateway clearing for a card payment. Tax the customer withheld is
    debited to WHT Receivable, so the invoice is cleared at the GROSS while the
    bank receives the net."""
    from apps.accounting.services import AccountMappingService
    from .models import Invoice

    amount = Decimal(str(payment.amount))
    wht = Decimal(str(getattr(payment, "wht_amount", 0) or 0))
    cash = amount - wht
    tender = cash_handling.receipt_account(organisation, payment)
    date = entry_date or invoice.issue_date
    debit_lines = []
    if cash != Z:
        debit_lines.append((tender, cash, Z))
    if wht > Z:
        from apps.accounting.foundation_accounts import wht_receivable_account
        debit_lines.append((wht_receivable_account(organisation), wht, Z))
    if invoice.status == Invoice.Status.PROFORMA:
        total = Decimal(str(invoice.total_amount))
        tax = Decimal(str(invoice.tax_amount or 0))
        # VAT is due when the money arrives (s.146(1)), whatever the old stamp on the invoice says
        vat_part = round_money(amount * tax / total) if total > Z else Z
        lines = debit_lines + [(deposits_account(organisation), Z, amount - vat_part)]
        if vat_part > Z:
            lines.append((AccountMappingService.resolve(organisation, "vat_output_account"), Z, vat_part))
        return _post(organisation, f"Deposit {invoice.invoice_number}", date, lines, user,
                     invoice.invoice_number, "sale_deposit", str(payment.id))
    lines = debit_lines + [(_ar(organisation, invoice), Z, amount)]
    # Credit-method invoices keep the entry type the credit ledger has always
    # used for a credit customer paying; every other invoice uses sale_receipt.
    source_type = "credit_payment" if invoice.payment_method == "credit" else "sale_receipt"
    return _post(organisation, f"Payment {invoice.invoice_number}", date, lines, user,
                 invoice.invoice_number, source_type, str(payment.id))


def reverse_invoice_entries(invoice, actor):
    """Reverse every entry the invoice owns (once each). Returns how many."""
    from apps.accounting.models import JournalEntry
    from apps.accounting.services import AccountingService

    cash_handling.assert_reversal_allowed(invoice)
    count = 0
    for entry in invoice_entries(invoice):
        if JournalEntry.objects.filter(
            organisation=invoice.organisation, source_type="reversal", source_ref=str(entry.id),
        ).exists():
            continue
        AccountingService.reverse_journal_entry(entry, actor)
        count += 1
    return count


def _tender_account_ids(organisation):
    """Accounts that hold money the business has taken in (till, bank, gateway)."""
    from apps.accounting.exceptions import GLAccountNotConfigured
    from apps.accounting.services import AccountingService

    ids = set()
    for method in ("cash", "bank_transfer", "pos", "card", "cheque"):
        try:
            ids.add(AccountingService.tender_asset_account(organisation, method).id)
        except GLAccountNotConfigured:
            pass
    try:
        from apps.accounting.foundation_accounts import gateway_clearing_account
        ids.add(gateway_clearing_account(organisation).id)
    except Exception:
        pass
    return ids


def void_invoice_entry(invoice, actor):
    """Undo everything the invoice posted with ONE mirror entry (source_type
    'invoice_void'): every line of every entry the invoice owns, debit and
    credit swapped, so a discount, VAT-inclusive price, delivery charge, store
    credit or deposit reverses exactly -- nothing is recomputed. Idempotent.

    Money the customer paid is NOT credited back to Cash/Bank here: it is credited to
    2060 Customer Refunds Payable (we owe it back), and the payout entry (cash paid at
    once; card / transfer when a manager confirms) takes it out of Cash/Bank later.
    Withholding tax the customer kept (1470) simply reverses with the rest.

    Returns (entry, refund_liability): the entry (None if the invoice owns no entries)
    and the amount that now sits in 2060."""
    from django.utils import timezone

    tender_ids = _tender_account_ids(invoice.organisation)
    cash_handling.assert_reversal_allowed(invoice)
    from apps.accounting.foundation_accounts import customer_refunds_payable_account
    payable_id = customer_refunds_payable_account(invoice.organisation).id
    lines = []
    owed_back = Z
    for entry in invoice_entries(invoice, live_only=True):
        for ln in entry.lines.select_related("account").all():
            debit, credit = Decimal(str(ln.credit)), Decimal(str(ln.debit))   # mirrored
            if entry.source_type == "deposit_refund" and ln.account_id == payable_id and debit > Z:
                # A part-refund already put this much in 2060 (and is paid, or waiting to be paid,
                # by its own payout). Take it off what the void still owes, so the customer is not
                # paid the same money twice.
                owed_back -= debit
                continue
            if ln.account_id in tender_ids and credit > Z:
                owed_back += credit                                          # cash that came in goes to 2060
                continue
            lines.append((ln.account, debit, credit))
    if owed_back > Z:
        from apps.accounting.foundation_accounts import customer_refunds_payable_account
        lines.append((customer_refunds_payable_account(invoice.organisation), Z, owed_back))
    if not lines:
        return None, Z
    entry = _post(
        invoice.organisation, f"Void invoice {invoice.invoice_number}", timezone.localdate(),
        lines, actor, f"VOID-{invoice.invoice_number}", "invoice_void", str(invoice.id),
    )
    return entry, owed_back


EDIT_REFUSAL = "Void this invoice and issue a new one to change amounts."


def repost_sale_entry(invoice, actor):
    """An edit changed the invoice's money: reverse the live sale entry and post
    it again at the invoice's current values, dated as the original. Refuses (and
    the caller's transaction rolls back) when the period is locked or the
    invoice has already been delivered (two entries to untangle)."""
    from apps.accounting.services import AccountingService
    from apps.accounting.models import JournalEntry

    live = [e for e in invoice_entries(invoice, live_only=True) if e.source_type in SALE_SOURCES]
    if not live:
        return None
    if len(live) > 1:
        raise ValueError(EDIT_REFUSAL)
    old = live[0]
    AccountingService.assert_period_open(
        invoice.organisation, old.entry_date, actor,
        ref=invoice.invoice_number, source=f"sale/{invoice.id}",
    )
    # the reversal belongs to the SAME period as the entry it undoes (the new entry is
    # posted there too), so each period ends at the right figures
    AccountingService.reverse_journal_entry(old, actor, entry_date=old.entry_date)
    revision = JournalEntry.objects.filter(
        organisation=invoice.organisation, source_type__in=SALE_SOURCES,
        source_ref__startswith=str(invoice.id),
    ).count()
    mode = "deferred" if old.source_type == "sale_deferred" else "full"
    return post_sale_entry(invoice.organisation, invoice, actor, mode=mode,
                           entry_date=old.entry_date, revision=revision)
