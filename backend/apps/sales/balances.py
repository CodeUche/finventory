"""
What is still owed on an invoice. One place, so the invoice, payments, AR Aging and every
other screen agree with Accounts Receivable in the ledger.

    owed = total - store credit used - money paid - what returns took off the debt
"""
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .models import Invoice, SalePayment, SaleReturn

ZERO = Decimal("0")

# Invoices that can still have money owing. "returned" is one: when every item comes back
# but the delivery charge is kept, that charge (and its VAT) is still owed.
OPEN_STATUSES = ("confirmed", "credit", "partially_paid", "overdue", "returned")


def live_payments(invoice):
    """The invoice's payment rows without bounced cheques. A bounced cheque is two rows, the
    cheque and its reversal: no money came in and none was refunded, so both are left out."""
    return invoice.payments.exclude(cheque_status="bounced")


def returns_credit(invoice) -> Decimal:
    """What returns took off the customer's debt: the returned value, less what was paid
    back in cash or bank and what went to store credit."""
    returns = SaleReturn.objects.filter(organisation=invoice.organisation_id, invoice=invoice)
    totals = returns.aggregate(total=Sum("total_refund"), to_credit=Sum("store_credit_amount"))
    if not totals["total"]:
        return ZERO
    paid_back = -(SalePayment.objects.filter(
        organisation=invoice.organisation_id, invoice=invoice, amount__lt=0,
        reference__in=list(returns.values_list("return_number", flat=True)),
    ).exclude(method="store_credit").aggregate(t=Sum("amount"))["t"] or ZERO)
    return max(totals["total"] - (totals["to_credit"] or ZERO) - paid_back, ZERO)


def balance_due(invoice) -> Decimal:
    owed = (Decimal(str(invoice.total_amount)) - Decimal(str(invoice.credit_applied or 0))
            - Decimal(str(invoice.amount_paid or 0)) - returns_credit(invoice))
    return max(owed, ZERO)


def settled_status(invoice) -> str:
    """An open invoice with nothing left owing is paid. "returned" and the rest stay."""
    if invoice.amount_due <= ZERO and invoice.status in (
        Invoice.Status.CONFIRMED, Invoice.Status.CREDIT,
        Invoice.Status.PARTIALLY_PAID, Invoice.Status.OVERDUE,
    ):
        return Invoice.Status.PAID
    return invoice.status


def store_balance(invoice) -> None:
    """Write the invoice's amount_due and status without firing save signals: correcting a
    balance must not send the invoice to FIRS again."""
    Invoice.objects.filter(pk=invoice.pk, organisation=invoice.organisation_id).update(
        amount_due=invoice.amount_due, status=invoice.status, updated_at=timezone.now())


def open_invoices(organisation):
    return Invoice.objects.filter(organisation=organisation, status__in=OPEN_STATUSES, amount_due__gt=0)
