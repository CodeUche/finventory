"""
Giving money back to customers, and the second-person approval that guards it.

Rules (accountant ruling, 0.4.3; the brief's version beats the product spec's):

* A void or refund ALWAYS needs a reason: a pick-list code plus a note. The note is
  required (10+ characters) for "Other" and for any void where money was taken.
* If money was received on the invoice, a SECOND person (manager or admin) must
  approve, always, whatever the amount. Voiding an unpaid / draft / proforma invoice
  needs only the reason.
* The owner may approve their own request (nobody is above them): no waiting, and the
  record is flagged "self-approved". An admin may do the same only when the business
  has no other manager/admin/owner who could approve. A manager never approves their own.
* A pending request blocks edits, staff payments, returns and delivery on that invoice.
  It expires after 7 days (the invoice is then normal again).
* Posting: a void or refund of money received credits 2060 Customer Refunds Payable
  (not Cash). Cash is paid out of the till straight away (DR 2060 CR Cash). Card, bank
  transfer and online money stays "Refund pending at provider" until a manager confirms
  with a date and a reference ("Mark refund done": DR 2060 CR Bank); "Refund failed"
  keeps the liability. We never show "Refunded" for provider money before confirmation.
* Everything is written to RefundAuditEntry, which can be added to but never changed.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.permissions import ROLE_HIERARCHY
from apps.core.utils import round_money

from .models import (
    VOID_REASONS, Invoice, RefundAuditEntry, RefundPayout, RefundRequest, SalePayment, SaleReturn,
)

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
REQUEST_LIFETIME_DAYS = 7
MIN_NOTE_LENGTH = 10
REASON_CODES = {code for code, _label in VOID_REASONS}
REASON_LABELS = dict(VOID_REASONS)
APPROVER_ROLES = ("owner", "admin", "manager")
REFUND_METHODS = ("cash", "bank_transfer", "card", "pos")


class RefundError(ValueError):
    """A plain-words refusal. `status` is the HTTP status the API uses."""

    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


# ── who is who ──────────────────────────────────────────────────────────────

def money_str(value) -> str:
    """Money as a plain two-decimal string for the API."""
    return str(round_money(Decimal(str(value or 0))))


def role_of(user, organisation):
    if getattr(user, "is_superuser", False):
        return "owner"
    m = user.memberships.filter(organisation=organisation, is_active=True).first()
    return m.role if m else ""


def is_manager_or_above(user, organisation) -> bool:
    return ROLE_HIERARCHY.get(role_of(user, organisation), 0) >= ROLE_HIERARCHY["manager"]


def approver_users(organisation, exclude=None):
    from apps.tenancy.models import Membership
    users = []
    for m in Membership.objects.filter(
        organisation=organisation, is_active=True, role__in=APPROVER_ROLES,
    ).select_related("user"):
        if exclude is not None and m.user_id == exclude.id:
            continue
        users.append(m.user)
    return users


def may_self_approve(user, organisation) -> bool:
    """Owner: always. Admin: only when nobody else could approve. Manager: never."""
    role = role_of(user, organisation)
    if role == "owner":
        return True
    if role == "admin":
        return not approver_users(organisation, exclude=user)
    return False


def can_decide(user, organisation, req: RefundRequest):
    """(allowed, reason it is not)."""
    if not is_manager_or_above(user, organisation):
        return False, "Only a manager, admin or the owner can decide this."
    if req.requested_by_id == user.id and not may_self_approve(user, organisation):
        return False, "You asked for this yourself, so someone else has to approve it."
    return True, ""


# ── reasons ─────────────────────────────────────────────────────────────────

def clean_reason(code, note, *, money_taken):
    code = (code or "").strip()
    note = (note or "").strip()
    if code not in REASON_CODES:
        raise RefundError("Choose a reason from the list.", 400)
    if len(note) > 500:
        raise RefundError("Keep the note under 500 characters.", 400)
    if (code == "other" or money_taken) and len(note) < MIN_NOTE_LENGTH:
        raise RefundError(
            "Write a short note (at least 10 characters) saying why the money is being given back."
            if money_taken else "Write a short note (at least 10 characters) for the reason 'Other'.", 400)
    return code, note


# ── audit ───────────────────────────────────────────────────────────────────

def audit(organisation, event, *, req=None, invoice=None, actor=None, old_status="", new_status="",
          amount=ZERO, method="", reason_code="", reason_note="", provider_reference="", details=None,
          self_approved=None, document_number=""):
    return RefundAuditEntry.objects.create(
        organisation=organisation, request=req, invoice=invoice or (req.invoice if req else None), event=event,
        kind=req.kind if req else "", document_number=document_number or (req.document_number if req else ""),
        actor=actor, actor_email=getattr(actor, "email", "") or "",
        requested_by_email=(req.requested_by.email if req and req.requested_by else ""),
        self_approved=bool(req.self_approved if (req is not None and self_approved is None) else self_approved),
        old_status=old_status, new_status=new_status, amount=amount, refund_method=method,
        reason_code=reason_code or (req.reason_code if req else ""),
        reason_note=reason_note or (req.reason_note if req else ""),
        provider_reference=provider_reference, details=details or {},
    )


def _notify(organisation, recipients, title, body, link=""):
    try:
        from apps.notifications.services import notify_after_commit
        notify_after_commit(organisation, recipients, category="sales", title=title, body=body, link=link)
    except Exception:
        logger.debug("refund notification failed", exc_info=True)


# ── money maths ─────────────────────────────────────────────────────────────

def tax_withheld(invoice) -> Decimal:
    """Tax the customer kept back from the live payments: it settled the invoice but never arrived."""
    from .withholding import withholding_summary
    return Decimal(str(withholding_summary(invoice)["wht"]))


def money_received(invoice) -> Decimal:
    """CASH the business is holding on this invoice: what really arrived (a payment less any tax the
    customer withheld) minus refunds already given back. A refund can never exceed this."""
    from .balances import live_payments
    pos = live_payments(invoice).filter(amount__gt=0).aggregate(t=Sum("amount"))["t"] or ZERO
    neg = live_payments(invoice).filter(amount__lt=0).aggregate(t=Sum("amount"))["t"] or ZERO
    return max(Decimal(str(pos)) - tax_withheld(invoice) + Decimal(str(neg)), ZERO)


def held_by_method(invoice) -> dict:
    """Cash held per payment method (net of tax withheld)."""
    from .balances import live_payments
    out = {}
    for p in live_payments(invoice):
        value = p.cash_received if Decimal(str(p.amount)) > 0 else Decimal(str(p.amount))
        out[p.method] = out.get(p.method, ZERO) + value
    return out


def value_delivered(invoice) -> Decimal:
    """What the customer has had in goods that money must cover (store credit used and
    returned goods are not covered by money)."""
    undelivered = (bool(invoice.is_deferred) and invoice.fulfilled_at is None) or invoice.status == Invoice.Status.PROFORMA
    if undelivered:
        return ZERO
    returned = SaleReturn.objects.filter(invoice=invoice).aggregate(t=Sum("total_refund"))["t"] or ZERO
    value = (Decimal(str(invoice.total_amount)) - Decimal(str(invoice.credit_applied or 0)) - Decimal(str(returned)))
    return max(value, ZERO)


def deposit_refund_cap(invoice) -> Decimal:
    """Most that can be given back without a void: money received minus value delivered. Tax the
    customer withheld counts towards what they paid for, but is never handed back in cash."""
    cash = money_received(invoice)
    return min(cash, max(cash + tax_withheld(invoice) - value_delivered(invoice), ZERO))


# ── requests: lookup and expiry ─────────────────────────────────────────────

def _expire(req: RefundRequest):
    """Mark an overdue pending request expired (idempotent)."""
    with transaction.atomic():
        locked = RefundRequest.objects.select_for_update().get(pk=req.pk)
        if locked.status != RefundRequest.Status.PENDING:
            return locked
        locked.status = RefundRequest.Status.EXPIRED
        locked.decided_at = timezone.now()
        locked.decision_note = "Expired: nobody decided within 7 days."
        locked.save(update_fields=["status", "decided_at", "decision_note", "updated_at"])
        audit(locked.organisation, RefundAuditEntry.Event.EXPIRED, req=locked, old_status="pending",
              new_status="expired", amount=locked.amount)
        if locked.requested_by:
            _notify(locked.organisation, [locked.requested_by], f"Request expired: {locked.document_number}",
                    "Nobody decided on this request within 7 days, so it has expired. The invoice is back to normal.",
                    link=f"/sales?invoice={locked.invoice_id}" if locked.invoice_id else "")
    return locked


def expire_stale(organisation=None, invoice=None) -> int:
    qs = RefundRequest.objects.filter(status=RefundRequest.Status.PENDING, expires_at__lte=timezone.now())
    if organisation is not None:
        qs = qs.filter(organisation=organisation)
    if invoice is not None:
        qs = qs.filter(invoice=invoice)
    n = 0
    for req in list(qs):
        _expire(req)
        n += 1
    return n


def pending_request(invoice, kind=None):
    """The open (not expired) request on this invoice, if any."""
    expire_stale(invoice.organisation, invoice)
    qs = RefundRequest.objects.filter(invoice=invoice, status=RefundRequest.Status.PENDING)
    if kind:
        qs = qs.filter(kind=kind)
    return qs.first()


def assert_not_pending(invoice, what="changed"):
    """Edits, staff payments, returns and delivery wait while a refund request is open."""
    if pending_request(invoice):
        raise ValueError(
            f"A request to give money back on {invoice.invoice_number} is waiting for approval, "
            f"so it cannot be {what} right now. Ask a manager to approve or reject the request first."
        )


# ── submitting ──────────────────────────────────────────────────────────────

def void_blockers(invoice):
    """Raise the plain-words reason this invoice cannot be voided, if there is one."""
    undelivered = bool(invoice.is_deferred) and invoice.fulfilled_at is None
    if invoice.status == Invoice.Status.VOIDED:
        raise ValueError("This invoice has already been voided.")
    if invoice.status == Invoice.Status.PAID and not undelivered:
        raise ValueError("Paid invoices cannot be voided without a return process.")
    if SaleReturn.objects.filter(invoice=invoice).exists():
        raise ValueError("This invoice has returns against it and cannot be voided.")


def describe_void(invoice) -> dict:
    """What a void would do, for the confirmation dialog and the API."""
    held = held_by_method(invoice)
    items = 0
    stock_left = invoice.status not in (Invoice.Status.DRAFT, Invoice.Status.PROFORMA) and not (
        invoice.is_deferred and invoice.fulfilled_at is None)
    if stock_left:
        items = sum(1 for i in invoice.items.all() if i.product.product_type != "service")
    received = money_received(invoice)
    pending = pending_request(invoice)
    return {
        "invoice_number": invoice.invoice_number,
        "money_received": money_str(received),
        "refund_by_method": {k: money_str(v) for k, v in held.items() if v > 0},
        "store_credit_returned": money_str(invoice.credit_applied),
        "stock_lines_returned": items,
        "needs_approval": received > 0,
        "pending_request_id": str(pending.id) if pending else None,
    }


def _create_request(organisation, kind, actor, reason_code, reason_note, *, invoice=None, customer=None,
                    amount=ZERO, method="", payload=None) -> RefundRequest:
    try:
        with transaction.atomic():
            req = RefundRequest.objects.create(
                organisation=organisation, kind=kind, invoice=invoice, customer=customer,
                document_number=invoice.invoice_number if invoice else (customer.code if customer else ""),
                amount=amount, refund_method=method, reason_code=reason_code, reason_note=reason_note,
                payload=payload or {}, requested_by=actor,
                expires_at=timezone.now() + timedelta(days=REQUEST_LIFETIME_DAYS),
            )
    except IntegrityError:
        raise RefundError("A request for this invoice is already waiting for approval.", 409)
    audit(organisation, RefundAuditEntry.Event.REQUESTED, req=req, actor=actor, new_status="pending",
          amount=amount, method=method)
    link = f"/sales?invoice={invoice.id}" if invoice else (f"/customers?customer={customer.id}" if customer else "")
    who = f"{actor.first_name} {actor.last_name}".strip() or actor.email
    what = {"void": "void", "deposit_refund": "refund part of the money paid on",
            "credit_cash_out": "pay out the store credit of"}[kind]
    _notify(organisation, approver_users(organisation, exclude=actor),
            f"Approval needed: {req.document_number}",
            f"{who} asks to {what} {req.document_number}. Reason: {REASON_LABELS.get(reason_code, reason_code)}. "
            f"Open it to approve or reject.", link=link)
    return req


@transaction.atomic
def submit_void(invoice, actor, reason_code, reason_note, request=None) -> dict:
    """Void now when no money was taken; otherwise ask for approval (or, for the owner,
    approve at once and flag it). Returns {"outcome": "voided"|"requested", ...}."""
    from .services import SaleService

    organisation = invoice.organisation
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk, organisation=organisation)
    void_blockers(invoice)
    if pending_request(invoice, RefundRequest.Kind.VOID):
        raise RefundError("A request to void this invoice is already waiting for approval.", 409)
    taken = money_received(invoice) > 0
    reason_code, reason_note = clean_reason(reason_code, reason_note, money_taken=taken)

    if not taken:
        invoice = SaleService.void_invoice(invoice, voided_by=actor, reason_code=reason_code, reason_note=reason_note)
        return {"outcome": "voided", "invoice": invoice, "request": None}

    req = _create_request(
        organisation, RefundRequest.Kind.VOID, actor, reason_code, reason_note, invoice=invoice,
        amount=money_received(invoice),
    )
    if may_self_approve(actor, organisation):
        req = decide_approve(req, actor, request=request)
        return {"outcome": "voided", "invoice": Invoice.objects.get(pk=invoice.pk), "request": req}
    return {"outcome": "requested", "invoice": invoice, "request": req}


@transaction.atomic
def submit_deposit_refund(invoice, actor, amount, method, reason_code, reason_note, request=None) -> dict:
    """Give back part of the money paid on an invoice (not a void). Always needs approval."""
    organisation = invoice.organisation
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk, organisation=organisation)
    _check_deposit_refund(invoice, amount, method)
    if pending_request(invoice):
        raise RefundError("A request on this invoice is already waiting for approval.", 409)
    reason_code, reason_note = clean_reason(reason_code, reason_note, money_taken=True)
    amount = round_money(Decimal(str(amount)))
    req = _create_request(
        organisation, RefundRequest.Kind.DEPOSIT_REFUND, actor, reason_code, reason_note, invoice=invoice,
        amount=amount, method=method, payload={"amount": str(amount), "method": method},
    )
    if may_self_approve(actor, organisation):
        req = decide_approve(req, actor, request=request)
        return {"outcome": "refunded", "invoice": Invoice.objects.get(pk=invoice.pk), "request": req}
    return {"outcome": "requested", "invoice": invoice, "request": req}


@transaction.atomic
def submit_credit_cash_out(customer, actor, amount, method, reason_code, reason_note, request=None) -> dict:
    """Pay a customer back unused store credit. Always needs approval."""
    from apps.customers import store_credit as sc

    organisation = customer.organisation
    if method not in sc.CASH_OUT_METHODS:
        raise RefundError("Choose how to pay it back: cash or bank transfer.", 400)
    amount = round_money(Decimal(str(amount or 0)))
    if amount <= 0:
        raise RefundError("The amount must be more than zero.", 400)
    balance = sc.balance_of(customer.pk, organisation)
    if amount > balance:
        raise RefundError(f"The customer only has {balance} of store credit.", 422)
    expire_stale(organisation)          # first, so an old unanswered request makes room for a new one
    if RefundRequest.objects.filter(
            customer=customer, kind=RefundRequest.Kind.CREDIT_CASH_OUT, status=RefundRequest.Status.PENDING,
            expires_at__gt=timezone.now()).exists():
        raise RefundError("A cash-out for this customer is already waiting for approval.", 409)
    reason_code, reason_note = clean_reason(reason_code, reason_note, money_taken=True)
    req = _create_request(
        organisation, RefundRequest.Kind.CREDIT_CASH_OUT, actor, reason_code, reason_note, customer=customer,
        amount=amount, method=method, payload={"amount": str(amount), "method": method},
    )
    if may_self_approve(actor, organisation):
        req = decide_approve(req, actor, request=request)
        return {"outcome": "paid_out", "request": req}
    return {"outcome": "requested", "request": req}


def _check_deposit_refund(invoice, amount, method):
    if invoice.status in (Invoice.Status.VOIDED, Invoice.Status.DRAFT, Invoice.Status.RETURNED):
        raise RefundError(f"A {invoice.get_status_display().lower()} invoice has no money to give back this way.", 422)
    try:
        amount = round_money(Decimal(str(amount)))
    except Exception:
        raise RefundError("Enter the amount as a number.", 400)
    if amount <= 0:
        raise RefundError("The amount must be more than zero.", 400)
    if method not in REFUND_METHODS:
        raise RefundError("Choose how to pay it back: cash, bank transfer or card.", 400)
    cap = deposit_refund_cap(invoice)
    if amount > cap:
        raise RefundError(
            f"At most {cap} can be given back here: the money received minus the goods already delivered. "
            "To cancel the whole sale, void it; to take goods back, process a return.", 422)
    if held_by_method(invoice).get(method, ZERO) < amount:
        raise RefundError("Pay it back the way the customer paid: that payment method did not take this much.", 422)


# ── deciding ────────────────────────────────────────────────────────────────

@transaction.atomic
def decide_approve(req: RefundRequest, actor, request=None) -> RefundRequest:
    """Approve and carry out. One transaction: either the money moves and the request is
    marked approved, or nothing happens and the request stays pending."""
    req = RefundRequest.objects.select_for_update(of=("self",)).select_related("invoice", "customer", "requested_by").get(pk=req.pk)
    organisation = req.organisation
    if req.status == RefundRequest.Status.PENDING and req.expires_at <= timezone.now():
        _expire(req)
        raise RefundError("This request has expired (7 days). Ask for it again.", 409)
    if req.status != RefundRequest.Status.PENDING:
        raise RefundError(f"This request was already {req.get_status_display().lower()}.", 409)
    ok, why = can_decide(actor, organisation, req)
    if not ok:
        raise PermissionDenied(why)
    self_approved = req.requested_by_id == actor.id

    req.status = RefundRequest.Status.APPROVED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.self_approved = self_approved
    req.save(update_fields=["status", "decided_by", "decided_at", "self_approved", "updated_at"])
    audit(organisation, RefundAuditEntry.Event.APPROVED, req=req, actor=actor, old_status="pending",
          new_status="approved", amount=req.amount, method=req.refund_method, self_approved=self_approved)

    _execute(req, actor, request)

    if req.requested_by_id and req.requested_by_id != actor.id:
        _notify(organisation, [req.requested_by], f"Approved: {req.document_number}",
                f"{actor.first_name or actor.email} approved your request and it has been carried out.",
                link=f"/sales?invoice={req.invoice_id}" if req.invoice_id else "")
    return req


@transaction.atomic
def decide_reject(req: RefundRequest, actor, note: str) -> RefundRequest:
    req = RefundRequest.objects.select_for_update(of=("self",)).select_related("invoice", "customer", "requested_by").get(pk=req.pk)
    organisation = req.organisation
    note = (note or "").strip()
    if len(note) < 3:
        raise RefundError("Say briefly why you are rejecting it.", 400)
    if req.status != RefundRequest.Status.PENDING:
        raise RefundError(f"This request was already {req.get_status_display().lower()}.", 409)
    # the person who asked may withdraw it; anyone else must be a manager or above
    withdrawing = req.requested_by_id == actor.id
    if not withdrawing and not is_manager_or_above(actor, organisation):
        raise PermissionDenied("Only a manager, admin or the owner can reject this.")
    new_status = RefundRequest.Status.CANCELLED if withdrawing else RefundRequest.Status.REJECTED
    req.status = new_status
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.decision_note = note
    req.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "updated_at"])
    audit(organisation, RefundAuditEntry.Event.CANCELLED if withdrawing else RefundAuditEntry.Event.REJECTED,
          req=req, actor=actor, old_status="pending", new_status=new_status, amount=req.amount, reason_note=note)
    if not withdrawing and req.requested_by_id:
        _notify(organisation, [req.requested_by], f"Rejected: {req.document_number}",
                f"{actor.first_name or actor.email} rejected your request. Reason: {note}",
                link=f"/sales?invoice={req.invoice_id}" if req.invoice_id else "")
    return req


def _execute(req: RefundRequest, actor, request):
    from .services import SaleService
    if req.kind == RefundRequest.Kind.VOID:
        SaleService.void_invoice(
            req.invoice, voided_by=actor, reason_code=req.reason_code, reason_note=req.reason_note, refund_request=req,
        )
    elif req.kind == RefundRequest.Kind.DEPOSIT_REFUND:
        execute_deposit_refund(
            req.invoice, actor, Decimal(str(req.payload["amount"])), req.payload["method"], refund_request=req,
        )
    elif req.kind == RefundRequest.Kind.CREDIT_CASH_OUT:
        execute_credit_cash_out(
            req.customer, actor, Decimal(str(req.payload["amount"])), req.payload["method"], refund_request=req,
        )


# ── payouts ─────────────────────────────────────────────────────────────────

def settlement_account(organisation, method, source_payment=None):
    """The asset account a refund is paid out of: where the original money sits TODAY
    (till, Bank, or Gateway clearing before the provider has settled it), so the refund goes
    back out of the account that really holds it."""
    from apps.accounting.services import AccountingService
    if source_payment is not None:
        from .cash_handling import cash_account_now
        return cash_account_now(source_payment)
    return AccountingService.tender_asset_account(organisation, method)


def _post_payout(payout: RefundPayout, actor, entry_date=None):
    """DR 2060 Customer Refunds Payable   CR Cash / Bank."""
    from apps.accounting.foundation_accounts import customer_refunds_payable_account
    from apps.accounting.services import AccountingService

    org = payout.organisation
    amount = Decimal(str(payout.liability_amount))
    if amount <= 0:
        return None
    return AccountingService.post_journal_entry(
        org, f"Refund paid {payout.document_number}", entry_date or timezone.localdate(),
        [(customer_refunds_payable_account(org), amount, ZERO),
         (settlement_account(org, payout.method, payout.source_payment), ZERO, amount)],
        actor, payout.document_number or "REFUND", "refund_payout", str(payout.id),
    )


def create_payouts(organisation, *, actor, rows, invoice=None, customer=None, req=None, reason_code="",
                   document_number=""):
    """rows: [{"method", "amount", "liability", "payment"}]. The 2060 liability has been
    posted by the caller; cash is paid out now, everything else waits for a person to
    confirm it."""
    out = []
    for r in rows:
        cash = r["method"] == "cash"
        payout = RefundPayout.objects.create(
            organisation=organisation, invoice=invoice, customer=customer or (invoice.customer if invoice else None),
            request=req, payment=r.get("payment"), source_payment=r.get("source_payment"), document_number=document_number or (invoice.invoice_number if invoice else ""),
            amount=r["amount"], method=r["method"], liability_amount=r["liability"],
            status=RefundPayout.Status.PAID if cash else RefundPayout.Status.PENDING,
            reason_code=reason_code, created_by=actor,
        )
        if cash:
            _post_payout(payout, actor)
            audit(organisation, RefundAuditEntry.Event.REFUND_PAID, req=req, invoice=invoice, actor=actor,
                  old_status="owed", new_status="paid", amount=payout.amount, method=payout.method,
                  document_number=payout.document_number)
        out.append(payout)
    return out


@transaction.atomic
def mark_refund_done(payout_id, actor, organisation, done_on, provider_reference):
    """A manager confirms the provider / bank really paid the customer back."""
    payout = RefundPayout.objects.select_for_update(of=("self",)).select_related("invoice").get(pk=payout_id, organisation=organisation)
    if not is_manager_or_above(actor, organisation):
        raise PermissionDenied("Only a manager, admin or the owner can confirm a refund.")
    if payout.status not in (RefundPayout.Status.PENDING, RefundPayout.Status.FAILED):
        raise RefundError(f"This refund is already {payout.get_status_display().lower()}.", 409)
    reference = (provider_reference or "").strip()
    if not reference:
        raise RefundError("Enter the provider or bank reference for this refund.", 400)
    if done_on is None:
        raise RefundError("Enter the date the money went back.", 400)
    if done_on > timezone.localdate():
        raise RefundError("The date cannot be in the future.", 400)
    # The person who approved the refund cannot also be the one who says it was paid (the owner
    # may, and it is flagged in the audit trail).
    approver = payout.request.decided_by_id if payout.request_id and payout.request else None
    self_confirmed = approver is not None and approver == actor.id
    if self_confirmed and not may_self_approve(actor, organisation):
        raise RefundError("You approved this refund, so someone else must confirm that it was paid.", 403)
    old = payout.status
    _post_payout(payout, actor, entry_date=done_on)
    payout.status = RefundPayout.Status.REFUNDED
    payout.provider_reference = reference[:100]
    payout.done_on = done_on
    payout.confirmed_by = actor
    payout.confirmed_at = timezone.now()
    payout.save(update_fields=["status", "provider_reference", "done_on", "confirmed_by", "confirmed_at", "updated_at"])
    audit(organisation, RefundAuditEntry.Event.REFUND_DONE, req=payout.request, invoice=payout.invoice, actor=actor,
          old_status=old, new_status="refunded", amount=payout.amount, method=payout.method,
          provider_reference=reference, document_number=payout.document_number,
          self_approved=True if self_confirmed else None,
          details={"done_on": done_on.isoformat(), **({"self_confirmed": True} if self_confirmed else {})})
    return payout


@transaction.atomic
def mark_refund_failed(payout_id, actor, organisation, note):
    """The provider rejected it. The money is still owed: the liability stays in 2060."""
    payout = RefundPayout.objects.select_for_update().get(pk=payout_id, organisation=organisation)
    if not is_manager_or_above(actor, organisation):
        raise PermissionDenied("Only a manager, admin or the owner can mark a refund as failed.")
    if payout.status != RefundPayout.Status.PENDING:
        raise RefundError(f"This refund is {payout.get_status_display().lower()}, so it cannot be marked failed.", 409)
    note = (note or "").strip()
    if len(note) < 3:
        raise RefundError("Say briefly what went wrong.", 400)
    payout.status = RefundPayout.Status.FAILED
    payout.failure_note = note
    payout.save(update_fields=["status", "failure_note", "updated_at"])
    audit(organisation, RefundAuditEntry.Event.REFUND_FAILED, req=payout.request, invoice=payout.invoice, actor=actor,
          old_status="pending", new_status="failed", amount=payout.amount, method=payout.method,
          reason_note=note, document_number=payout.document_number)
    _notify(organisation, approver_users(organisation, exclude=actor),
            f"Refund failed: {payout.document_number}",
            f"The refund of {payout.amount} for {payout.document_number} did not go through. It is still owed to the customer. {note}",
            link=f"/sales?invoice={payout.invoice_id}" if payout.invoice_id else "")
    return payout


def refunds_payable_reconciliation(organisation) -> dict:
    """2060 against the refunds we still owe (pending or failed payouts)."""
    from apps.accounting.foundation_accounts import customer_refunds_payable_account
    from apps.accounting.services import AccountingService

    control = AccountingService._ledger_balance(customer_refunds_payable_account(organisation))
    sub = RefundPayout.objects.filter(
        organisation=organisation, status__in=(RefundPayout.Status.PENDING, RefundPayout.Status.FAILED),
    ).aggregate(t=Sum("liability_amount"))["t"] or ZERO
    variance = Decimal(str(control)) - Decimal(str(sub))
    return {"name": "Customer Refunds Payable", "control": Decimal(str(control)), "subledger": Decimal(str(sub)),
            "variance": variance, "reconciled": abs(variance) < Decimal("0.01")}


# ── executing a deposit refund and a cash-out ───────────────────────────────

def execute_deposit_refund(invoice, actor, amount, method, refund_request=None):
    """Money back on an invoice that is staying alive. No revenue effect.

    * invoice: the customer owes that money again, DR Accounts Receivable CR 2060
      (the same as the 'overpayment' entry in the ruling);
    * proforma deposit: reverses the deposit receipt, DR 2050 (and the VAT the receipt
      booked) CR 2060.
    Then the payout: cash now, anything else waits for confirmation."""
    from apps.accounting.foundation_accounts import customer_refunds_payable_account
    from apps.accounting.services import AccountingService, AccountMappingService
    from . import ledger
    from .services import SaleService

    organisation = invoice.organisation
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk, organisation=organisation)
    amount = round_money(Decimal(str(amount)))
    _check_deposit_refund(invoice, amount, method)

    payable = customer_refunds_payable_account(organisation)
    if invoice.status == Invoice.Status.PROFORMA:
        total = Decimal(str(invoice.total_amount))
        tax = Decimal(str(invoice.tax_amount or 0))
        vat_part = round_money(amount * tax / total) if total > ZERO else ZERO
        lines = [(ledger.deposits_account(organisation), amount - vat_part, ZERO)]
        if vat_part > ZERO:
            lines.append((AccountMappingService.resolve(organisation, "vat_output_account"), vat_part, ZERO))
    else:
        lines = [(ledger._ar(organisation, invoice), amount, ZERO)]
    lines.append((payable, ZERO, amount))

    refund_row = SalePayment.objects.create(
        organisation=organisation, invoice=invoice, amount=-amount, method=method,
        reference=f"REFUND-{invoice.invoice_number}", notes="Part of the money paid, given back",
        received_by=actor,
        till_session=SaleService._open_till_for(organisation, actor) if method == "cash" else None,
    )
    AccountingService.post_journal_entry(
        organisation, f"Refund of money held on {invoice.invoice_number}", timezone.localdate(), lines, actor,
        ref=invoice.invoice_number, source_type="deposit_refund", source_ref=str(refund_row.id),
    )

    # the invoice's own figures, and what the customer owes again
    invoice.amount_paid = Decimal(str(invoice.amount_paid)) - amount
    credit_used = Decimal(str(invoice.credit_applied or 0))
    from . import balances
    invoice.amount_due = balances.balance_due(invoice)
    if invoice.status != Invoice.Status.PROFORMA:
        if invoice.amount_paid + credit_used >= Decimal(str(invoice.total_amount)):
            invoice.status = Invoice.Status.PAID
        elif invoice.amount_paid > ZERO:
            invoice.status = Invoice.Status.PARTIALLY_PAID
        elif invoice.status in (Invoice.Status.PAID, Invoice.Status.PARTIALLY_PAID):
            invoice.status = Invoice.Status.CONFIRMED
        invoice.status = balances.settled_status(invoice)
    invoice.save(update_fields=["amount_paid", "amount_due", "status", "updated_at"])
    if invoice.status != Invoice.Status.PROFORMA and invoice.customer_id:
        from apps.credits.services import CreditService
        CreditService.record_credit_debit(
            organisation=organisation, customer=invoice.customer, amount=amount, invoice=invoice,
            due_date=invoice.due_date, recorded_by=actor, description=f"Money refunded – {invoice.invoice_number}",
        )

    payouts = create_payouts(
        organisation, actor=actor, invoice=invoice, req=refund_request,
        reason_code=refund_request.reason_code if refund_request else "",
        rows=[{"method": method, "amount": amount, "liability": amount, "payment": refund_row,
               "source_payment": invoice.payments.filter(method=method, amount__gt=0).order_by("received_at").first()}],
    )
    audit(organisation, RefundAuditEntry.Event.EXECUTED, req=refund_request, invoice=invoice, actor=actor,
          old_status="", new_status="deposit_refunded", amount=amount, method=method,
          document_number=invoice.invoice_number,
          details={"invoice_status": invoice.status, "amount_paid_after": str(invoice.amount_paid)})
    return payouts


def execute_credit_cash_out(customer, actor, amount, method, refund_request=None):
    from apps.customers import store_credit as sc

    organisation = customer.organisation
    amount = round_money(Decimal(str(amount)))
    till = None
    if method == "cash":
        from .services import SaleService
        till = SaleService._open_till_for(organisation, actor)
    # method and till are written WITH the movement: the store-credit ledger is add-only (F5)
    sc.cash_out_to_payable(organisation, customer, amount, actor,
                           request_id=refund_request.id if refund_request else "", method=method, till_session=till)
    payouts = create_payouts(
        organisation, actor=actor, customer=customer, req=refund_request, document_number=customer.code,
        reason_code=refund_request.reason_code if refund_request else "",
        rows=[{"method": method, "amount": amount, "liability": amount, "payment": None}],
    )
    audit(organisation, RefundAuditEntry.Event.EXECUTED, req=refund_request, actor=actor,
          old_status="", new_status="credit_cashed_out", amount=amount, method=method,
          document_number=customer.code, details={"customer": customer.name})
    return payouts
