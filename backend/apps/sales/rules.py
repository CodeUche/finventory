"""
Named switches for the sales tax / posting rules that still need a licensed
tax adviser's sign-off. Each one defaults to the rule the tax-domain expert
recommended (Nigeria Tax Act 2025, s.146, 148, 152) and can be flipped from
Django settings (SALES_* names below) without a code change.

Plain-words list:

VAT_TIMING (fixed, no longer a choice)
    VAT is owed at the EARLIEST of: the invoice being issued, money being received,
    or the goods being delivered (Nigeria Tax Act 2025, s.146(1)). Delivery is never
    the only trigger once an invoice exists or money has come in, so every sale books
    its VAT when it is raised or when a deposit is received. The old "delivery" option
    is gone; SALES_VAT_TIMING is ignored. Invoices that were already stamped "delivery"
    before this change keep their ledger entries as they are (the stamp column is kept
    for history) and the VAT worksheet flags them as older invoices.

DELIVERY_VAT_FOLLOWS_GOODS (default True)
    The delivery charge carries the same VAT rate as the goods it travels
    with: 7.5% on taxable lines, 0% on zero-rated or exempt lines, and a
    mixed basket is split between its lines in proportion to their value
    (apps.sales.delivery_vat). False = delivery carries no VAT (the old behaviour).
    Ships ON (0.4.3): the launch gate passed -- returns hand back delivery VAT when the
    delivery is refunded, one server-computed figure is shown by the New sale page, Edit
    Invoice, the storefront, receipts and documents, and delivery posts to its own Delivery
    Income account. The decision is read ONCE, when an invoice is created, and stamped on it
    (Invoice.delivery_vat_applied); an invoice keeps that treatment when edited. The screens
    read the flag from the server (GET /api/v1/sales/config/), never hard-code it.

SURCHARGE_TAXED_LIKE_DISCOUNT (default True)
    A positive whole-invoice adjustment (surcharge) is spread across the
    lines BEFORE VAT, exactly like a discount in reverse, so it carries VAT.
    False = a surcharge is rejected (only discounts accepted).

NOT BUILT (no control on the page for them yet, listed so nobody assumes):
    * refundable security deposit held outside VAT until applied
    * discount after supply as a credit note referencing the original invoice
      (the existing sales-return credit note already covers returns)
"""

from django.conf import settings

VAT_TIMING_INVOICE = "invoice"
VAT_TIMING_DELIVERY = "delivery"


def vat_timing() -> str:
    # One live rule. (VAT_TIMING_DELIVERY stays defined only to read old invoice stamps.)
    return VAT_TIMING_INVOICE


def vat_due_at_invoice() -> bool:
    return vat_timing() == VAT_TIMING_INVOICE


def delivery_vat_follows_goods() -> bool:
    return bool(getattr(settings, "SALES_DELIVERY_VAT_FOLLOWS_GOODS", True))


def surcharge_taxed_like_discount() -> bool:
    return bool(getattr(settings, "SALES_SURCHARGE_TAXED_LIKE_DISCOUNT", True))


# ── 0.4.3 cash handling (work package D) ────────────────────────────────────

def wht_write_off_months() -> int:
    """How long a customer's WHT credit note may stay outstanding before the
    withheld tax can be written off (DR Tax expense, CR WHT Receivable).
    Default 12 months. The period is the OUTSIDE ACCOUNTANT's decision: change it
    with the SALES_WHT_WRITE_OFF_MONTHS setting, never in code."""
    try:
        return max(1, int(getattr(settings, "SALES_WHT_WRITE_OFF_MONTHS", 12)))
    except (TypeError, ValueError):
        return 12
