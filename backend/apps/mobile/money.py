"""
Phone sale and payment rules (phone_sale_payment_rules.md, Part A and Part B).

Two writes only: a new sale (POST sales/invoices/) and a payment on an open invoice
(POST sales/invoices/<id>/pay/). They run through the SAME view code, SaleService.create_sale
and SaleService.record_payment as the desktop, so there is exactly one posting path. This module
adds only checks around that path and posts nothing itself:

  before the view runs (called by the gate)  : the input rules, the locked month with NO posting
                                               grant, the currency, the credit and part-paid refusal
  inside the view's transaction (after the   : the ceilings (per sale, per payment, per person per
  service has priced the sale)                 day), the mandatory "made on phone" audit line

A refusal after pricing raises MoneyRefused (a ValueError), which the view turns into a 422 and the
idempotency wrapper rolls the whole transaction back, key row included.
"""

import uuid
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone

from .authentication import _bad

TWO_DP = Decimal("0.01")
SALE_METHODS = ("cash", "bank_transfer", "pos", "credit")
PAYMENT_METHODS = ("cash", "bank_transfer", "pos")
PAYABLE_STATES = ("confirmed", "partially_paid", "credit", "overdue")
MAX_LINES = 50
MAX_QTY = Decimal("10000")
SALE_ITEM_KEYS = frozenset({"product_id", "quantity"})


class MoneyRefused(ValueError):
    """A phone money rule said no after pricing. Becomes a 422 with this plain message."""


def _money_text(value) -> str:
    return f"{Decimal(value):,.2f}"


def _two_dp(value, field, *, low, high=None):
    """A plain decimal with at most 2 decimals. Refused, never rounded."""
    if isinstance(value, bool) or value is None or isinstance(value, (list, dict)):
        raise _bad("invalid_amount", f"{field}: a valid number is required.")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise _bad("invalid_amount", f"{field}: a valid number is required.")
    if not number.is_finite():
        raise _bad("invalid_amount", f"{field}: a valid number is required.")
    if number != number.quantize(TWO_DP):
        raise _bad("invalid_amount", f"{field}: use at most 2 decimal places.")
    if number < low or (high is not None and number > high):
        raise _bad("invalid_amount", f"{field}: out of range.")
    return number


def _today():
    return timezone.localdate()


def _refuse_locked_month(org):
    """A locked month is locked on a phone even for a person holding a posting grant (user=None)."""
    from apps.accounting.services import AccountingService

    today = _today()
    # Fail closed: if the check itself errors, the month is treated as locked.
    try:
        locked = AccountingService.is_period_locked(org, today, user=None)
        message = (AccountingService.closed_year_message(org, today) if locked else None)
    except Exception:
        locked, message = True, None
    if locked:
        raise _bad("period_locked", message or "This month is closed. Ask your accountant to use the desktop app.", 422)


def _refuse_other_currency(org):
    if (org.currency or "NGN").upper() != "NGN":
        raise _bad("currency_not_supported_on_phone",
                   "This business does not sell in naira. Use the desktop app for sales.", 422)


STALE_HOURS = 72
FUTURE_SLACK_MINUTES = 5
STALE_MESSAGE = ("This was saved on the phone more than 3 days ago. "
                 "Check the Audity desktop app before recording it again.")


def _limit_text(limit, what) -> str:
    return f"This amount is above the phone limit of {_money_text(limit)} for one {what}. Record it on the desktop."


def _saved_answer_exists(request, org, user, action) -> bool:
    """True if this person already has a live saved answer for this Idempotency-Key and action.
    Then the request is a RETRY: the old answer decides, and the state rules below (balance, status,
    locked month, age) are not applied to it. The same key with another body is still refused (409)
    by the saved-answer code itself."""
    from django.utils import timezone as tz
    from apps.core.idempotency import _plain_key, scoped_key
    from apps.core.models import IdempotencyRecord

    raw = request.headers.get("Idempotency-Key", "").strip()
    if not raw or user is None:
        return False
    keys = [scoped_key(action, org.id, raw, user.id), scoped_key(action, org.id, raw),
            _plain_key(action, org.id, raw), _plain_key(action, org.id, raw, user.id)]
    now = tz.now()
    for row in IdempotencyRecord.objects.filter(user_id=user.id, organisation_id=org.id, key__in=keys):
        if row.expires_at > now or row.response_status == 0:
            return True
    return False


def _client_time(request):
    """The phone's own save time (X-Client-Created-At, ISO with a zone). None when not sent.
    Remembered on the request so the audit line and the invoice note can carry it."""
    raw = request.headers.get("X-Client-Created-At", "").strip()
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise _bad("invalid_client_time", "The date on your phone looks wrong. "
                   "Check your phone's date and time, then try again.")
    now = timezone.now()
    if when > now + timedelta(minutes=FUTURE_SLACK_MINUTES):
        raise _bad("invalid_client_time", "The date on your phone looks wrong. "
                   "Check your phone's date and time, then try again.")
    if now - when > timedelta(hours=STALE_HOURS):
        raise _bad("stale_offline_request", STALE_MESSAGE, 422)
    request._request._mobile_client_time = when.astimezone(dt_tz.utc).isoformat()
    return when


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


# ── before the view runs ──────────────────────────────────────────────────────

def sale_pre(request, org, user=None):
    from apps.inventory.models import Product

    data = request.data
    method = data.get("payment_method")
    if method not in SALE_METHODS:
        raise _bad("invalid_payment_method", "payment_method must be cash, bank_transfer, pos or credit.")
    if method == "credit" and not getattr(settings, "MOBILE_ALLOW_CREDIT_SALE", False):
        raise _bad("credit_sale_not_on_phone",
                   "Credit sales cannot be made on the phone. Record this sale on the desktop.", 422)
    if method == "credit" and not data.get("customer_id"):
        raise _bad("customer_required", "A customer is required for a credit sale.")
    if not data.get("warehouse_id"):
        raise _bad("warehouse_required", "warehouse_id is required.")

    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_LINES:
        raise _bad("invalid_items", f"Send between 1 and {MAX_LINES} items.")
    wanted = set()
    for line in items:
        if not isinstance(line, dict):
            raise _bad("invalid_items", "Each item must be an object.")
        extra = sorted(set(line.keys()) - SALE_ITEM_KEYS)
        if extra:
            raise _bad("field_not_allowed_on_phone",
                       "These item fields cannot be sent from the phone app: " + ", ".join(extra))
        if not _is_uuid(line.get("product_id")) or "quantity" not in line:
            raise _bad("invalid_items", "Each item needs product_id and quantity.")
        _two_dp(line["quantity"], "quantity", low=TWO_DP, high=MAX_QTY)
        wanted.add(str(uuid.UUID(str(line["product_id"]))))
    found = Product.objects.filter(organisation=org, pk__in=wanted).count()
    if found != len(wanted):
        raise _bad("invalid_reference", "product_id: not found in this business.")

    if "amount_paid" in data:
        _two_dp(data["amount_paid"], "amount_paid", low=Decimal("0"))
    notes = data.get("notes", "")
    if not isinstance(notes, str) or len(notes) > 200:
        raise _bad("invalid_notes", "notes must be text of at most 200 characters.")

    if _saved_answer_exists(request, org, user, "invoice:create"):
        return                                   # a retry: the saved answer decides
    if Product.objects.filter(organisation=org, pk__in=wanted, is_active=False).exists():
        raise _bad("product_inactive", "One of these products is switched off and cannot be sold.", 422)
    _client_time(request)
    _refuse_other_currency(org)
    _refuse_locked_month(org)


def payment_pre(request, org, pk, user=None):
    from apps.sales.models import Invoice

    data = request.data
    amount = _two_dp(data.get("amount"), "amount", low=TWO_DP)
    if amount > Decimal(str(settings.MOBILE_PAYMENT_MAX_AMOUNT)):
        raise _bad("above_phone_limit", _limit_text(settings.MOBILE_PAYMENT_MAX_AMOUNT, "payment"), 422)
    if data.get("method") not in PAYMENT_METHODS:
        raise _bad("invalid_payment_method", "method must be cash, bank_transfer or pos.")
    reference = data.get("reference", "")
    if not isinstance(reference, str) or len(reference) > 100:
        raise _bad("invalid_reference_text", "reference must be text of at most 100 characters.")

    invoice = None
    if _is_uuid(pk):
        invoice = Invoice.objects.filter(pk=pk, organisation=org).first()
    if invoice is None:
        raise _bad("not_found", "Invoice not found.", 404)
    if _saved_answer_exists(request, org, user, f"invoice:pay:{pk}"):
        return                                   # a retry after a lost reply: judged by the saved answer
    _client_time(request)
    if invoice.status not in PAYABLE_STATES:
        raise _bad("invoice_not_payable", "This invoice cannot take a payment on the phone.", 422)
    if amount > (invoice.amount_due or Decimal("0")):
        raise _bad("exceeds_balance",
                   f"The payment is more than the balance of {_money_text(invoice.amount_due)}.", 422)
    _refuse_other_currency(org)
    _refuse_locked_month(org)


def _treatment_label(item):
    """How a line was taxed, in words. Read from the product's VAT class at sale time."""
    if (item.tax_rate or 0) > 0:
        return "Standard rate"
    product = item.product
    cls = getattr(product, "tax_class", None)
    if cls is not None and product.is_taxable and item.invoice.organisation.charges_vat:
        return "Exempt" if cls.treatment == "exempt" else "Zero-rated"
    return "No VAT"


def decorate_sale_reply(reply, invoice, org):
    """Add vat_charged and a per-line tax_treatment to the phone's sale reply (rules R-VAT-3, B11)."""
    reply = dict(reply)
    reply["vat_charged"] = bool(org.charges_vat)
    labels = {str(i.pk): _treatment_label(i) for i in invoice.items.select_related("product__tax_class")}
    reply["items"] = [{**line, "tax_treatment": labels.get(str(line.get("id")), "No VAT")}
                      for line in reply.get("items", [])]
    return reply


# ── inside the view's transaction ─────────────────────────────────────────────

def _check_ceilings(user, org, amount, one_limit, what):
    from apps.core.middleware import _set_org
    from .models import MobileDailyTotal

    if amount > Decimal(str(one_limit)):
        raise MoneyRefused(_limit_text(one_limit, what))
    # The daily-total table is under row-level security: name the business before touching it
    # (the same business the request already runs for, so this never widens anything).
    _set_org(str(org.id))
    row, _ = MobileDailyTotal.objects.select_for_update().get_or_create(
        user=user, organisation=org, day=_today(), defaults={"total": Decimal("0"), "entries": 0},
    )
    if (row.total + amount > Decimal(str(settings.MOBILE_DAILY_MAX_AMOUNT))
            or row.entries + 1 > int(settings.MOBILE_DAILY_MAX_COUNT)):
        raise MoneyRefused("You have reached the phone limit for today. Record this on the desktop.")
    row.total = row.total + amount
    row.entries = row.entries + 1
    row.save(update_fields=["total", "entries"])


def _write_marked_audit(request, org, *, model_name, obj, changes):
    """The audit line is part of the money write: if it cannot be saved, or comes out without the
    phone marker, the whole transaction is refused."""
    from apps.core.models import AuditLog

    when = getattr(request, "_mobile_client_time", None)
    if when:
        changes = {**changes, "client_created_at": when}          # the phone's own save time
    AuditLog.log(
        action=AuditLog.CREATE, user=request.user, organisation=org, model_name=model_name,
        object_id=str(obj.id), object_repr=str(obj), changes=changes, request=request,
    )
    saved = AuditLog.objects.filter(
        organisation_id=org.id, model_name=model_name, object_id=str(obj.id)).order_by("-created_at").first()
    marker = (saved.changes or {}).get("_made_on_phone") if saved is not None else None
    if not marker:
        raise MoneyRefused("This could not be recorded safely. Nothing was saved. Try again.")


def after_sale(request, org, invoice, changes):
    paid_in_full = invoice.status == "paid" or (invoice.amount_due or Decimal("0")) == Decimal("0")
    if not paid_in_full:
        if not getattr(settings, "MOBILE_ALLOW_CREDIT_SALE", False):
            raise MoneyRefused("Part payment and credit sales cannot be recorded on the phone. "
                               "Record this sale on the desktop.")
        # Switch on (founder decision Q4 pending): stricter than the desktop on purpose. A limit of 0
        # means no phone credit, and the customer's balance, which already holds this sale's unpaid
        # part, may not pass the limit.
        customer = invoice.customer
        limit = Decimal(str(getattr(customer, "credit_limit", 0) or 0))
        if customer is None or limit <= 0 or Decimal(str(customer.outstanding_balance or 0)) > limit:
            raise MoneyRefused("Credit limit reached. Record this sale on the desktop.")
    if (invoice.total_amount or Decimal("0")) <= Decimal("0"):
        raise MoneyRefused("A sale of nothing cannot be recorded.")
    _check_ceilings(request.user, org, Decimal(invoice.total_amount), settings.MOBILE_SALE_MAX_AMOUNT, "sale")
    when = getattr(request, "_mobile_client_time", None)
    if when:
        local = timezone.localtime(datetime.fromisoformat(when))          # business time (Africa/Lagos)
        note = f"Saved on the phone at {local.day} {local:%b %Y, %H:%M}"
        invoice.notes = f"{invoice.notes}\n{note}".strip() if invoice.notes else note
        invoice.save(update_fields=["notes"])
    _write_marked_audit(request, org, model_name="Invoice", obj=invoice, changes=changes)


def after_payment(request, org, payment, changes):
    _check_ceilings(request.user, org, Decimal(payment.amount), settings.MOBILE_PAYMENT_MAX_AMOUNT, "payment")
    _write_marked_audit(request, org, model_name="SalePayment", obj=payment, changes=changes)
