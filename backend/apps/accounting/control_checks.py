"""
Daily control checks: does each control account in the ledger equal the open items
behind it? (0.4.3 work package D, item 11.)

Why: a ledger that "balances" can still be wrong. If Accounts Receivable says
NGN 1,000,000 but the customers only owe NGN 950,000, a posting went somewhere it
should not have. These checks compare the ledger balance with the list of open items
that is supposed to make it up, once a day, and raise a flag in GL Health.

Built in here: Accounts Receivable, Accounts Payable, WHT Receivable, Undeposited
funds, Gateway clearing.

HOW OTHER WORK PACKAGES ADD A CHECK (no edits to this file needed):

    from apps.accounting.control_checks import register_control_check

    @register_control_check("store_credit", "Customer Deposits (store credit)")
    def _check(organisation):
        return {"control": <ledger balance>, "subledger": <open items total>,
                "detail": "optional plain words"}

Return `None` to skip a check for an organisation that has not set the account up.
Put the registration at import time of your own module and make sure that module is
imported from your app's `apps.py` `ready()` (the same way signals are wired).

Some accounts have extra movements that are not "open items" (for example refunds
paid out of Gateway clearing). A module can declare them without replacing the check:

    from apps.accounting.control_checks import add_subledger_adjustment
    add_subledger_adjustment("gateway_clearing", lambda organisation: <amount to subtract>)

The adjustment is SUBTRACTED from the open-items total.
"""

import logging
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

logger = logging.getLogger(__name__)
Z = Decimal("0")
TOLERANCE = Decimal("0.01")

_CHECKS = {}        # key -> (label, fn)
_ADJUSTMENTS = {}   # key -> [fn]


def register_control_check(key, label):
    """Decorator: add a check. Registering the same key again replaces it."""
    def deco(fn):
        _CHECKS[key] = (label, fn)
        return fn
    return deco


def add_subledger_adjustment(key, fn):
    _ADJUSTMENTS.setdefault(key, []).append(fn)


def registered_keys():
    return list(_CHECKS)


def run_checks(organisation):
    """Run every registered check now. Returns a list of result dicts. A check that
    raises is reported as failed with a plain note rather than hiding the others."""
    results = []
    for key, (label, fn) in _CHECKS.items():
        try:
            out = fn(organisation)
        except Exception as exc:  # one broken check must not hide the rest
            logger.exception("control check %s failed for %s", key, organisation.id)
            results.append({"key": key, "label": label, "control": Z, "subledger": Z, "variance": Z,
                            "ok": False, "detail": f"Could not be checked ({type(exc).__name__})."})
            continue
        if out is None:
            continue
        control = Decimal(str(out["control"]))
        sub = Decimal(str(out["subledger"]))
        for adj in _ADJUSTMENTS.get(key, []):
            try:
                sub -= Decimal(str(adj(organisation) or 0))
            except Exception:
                logger.exception("control check adjustment for %s failed", key)
        variance = control - sub
        ok = abs(variance) < TOLERANCE
        detail = out.get("detail", "")
        if not ok:
            detail = (detail + " " if detail else "") + (
                f"The ledger is {abs(variance):,.2f} {'higher' if variance > 0 else 'lower'} "
                f"than the open items behind it.")
        results.append({"key": key, "label": label, "control": control, "subledger": sub,
                        "variance": variance, "ok": ok, "detail": detail})
    return results


def summary(organisation):
    """What GL Health shows: every check plus one flag."""
    results = run_checks(organisation)
    from .control_check_models import ControlCheckRun
    last = ControlCheckRun.objects.filter(organisation=organisation).order_by("-run_date").values_list(
        "run_date", flat=True).first()
    return {
        "checks": [{**r, "control": str(r["control"]), "subledger": str(r["subledger"]),
                    "variance": str(r["variance"])} for r in results],
        "all_ok": all(r["ok"] for r in results),
        "failing": [r["label"] for r in results if not r["ok"]],
        "last_daily_run": str(last) if last else None,
    }


def _alert(organisation, failing):
    """Tell the people who can act on it. Never raises."""
    try:
        from apps.notifications.services import notify
        from apps.tenancy.models import Membership
        rows = Membership.objects.filter(
            organisation=organisation, role__in=["owner", "admin", "accountant", "manager"], is_active=True,
        ).select_related("user")
        notify(
            organisation, [m.user for m in rows], category="system",
            title="A ledger check is off",
            body="These do not match the records behind them: " + ", ".join(failing)
                 + ". Open GL Health to see by how much.",
            link="/accounting/gl-health",
        )
    except Exception:  # pragma: no cover
        logger.warning("control check alert failed for %s", organisation.id, exc_info=True)


def run_daily(organisation, run_date=None):
    """Run the checks, keep one row per check per day, and alert on a NEW failure
    (a check that was fine, or not yet recorded, and is now off). Safe to run twice a day."""
    from .control_check_models import ControlCheckRun

    run_date = run_date or timezone.localdate()
    newly_failing = []
    results = run_checks(organisation)
    for r in results:
        # "new failure" = not already failing as of the last recorded run (today's own
        # earlier run counts, so running twice in a day does not alert twice)
        prev = ControlCheckRun.objects.filter(
            organisation=organisation, check_key=r["key"], run_date__lte=run_date).order_by("-run_date").first()
        row, created = ControlCheckRun.objects.update_or_create(
            organisation=organisation, check_key=r["key"], run_date=run_date,
            defaults=dict(label=r["label"], control_balance=r["control"], subledger_balance=r["subledger"],
                          variance=r["variance"], ok=r["ok"], detail=r["detail"][:300]),
        )
        if not r["ok"] and (prev is None or prev.ok):
            newly_failing.append(r["label"])
    if newly_failing:
        _alert(organisation, newly_failing)
    return results


# ── the built-in checks ─────────────────────────────────────────────────────

def _balance(account):
    from .services import AccountingService
    return AccountingService._ledger_balance(account)


@register_control_check("accounts_receivable", "Accounts Receivable")
def _check_ar(organisation):
    from apps.customers.models import Customer
    from .services import AccountingService
    acct = AccountingService._mapped_or_code(organisation, "accounts_receivable", "1100")
    if acct is None:
        return None
    sub = Customer.objects.filter(organisation=organisation).aggregate(t=Sum("outstanding_balance"))["t"] or Z
    return {"control": _balance(acct), "subledger": sub, "detail": "What customers owe, by customer."}


@register_control_check("accounts_payable", "Accounts Payable")
def _check_ap(organisation):
    from apps.bills.models import Bill
    from .services import AccountingService
    acct = AccountingService._mapped_or_code(organisation, "accounts_payable", "2001")
    if acct is None:
        return None
    sub = Bill.objects.filter(organisation=organisation).aggregate(t=Sum("amount_due"))["t"] or Z
    return {"control": _balance(acct), "subledger": sub, "detail": "What you owe suppliers, by bill."}


def _role_account(organisation, accessor_name):
    from . import foundation_accounts
    from .exceptions import GLAccountNotConfigured
    try:
        return getattr(foundation_accounts, accessor_name)(organisation)
    except GLAccountNotConfigured:
        return None


@register_control_check("wht_receivable", "WHT Receivable (tax customers withheld)")
def _check_wht(organisation):
    from apps.sales.cash_models import SaleWithholding
    acct = _role_account(organisation, "wht_receivable_account")
    if acct is None:
        return None
    sub = SaleWithholding.objects.filter(
        organisation=organisation, status=SaleWithholding.Status.OUTSTANDING,
    ).aggregate(t=Sum("amount"))["t"] or Z
    return {"control": _balance(acct), "subledger": sub,
            "detail": "Tax withheld by customers whose credit note has not arrived."}


@register_control_check("undeposited_funds", "Undeposited funds (cheques not banked)")
def _check_undeposited(organisation):
    from apps.sales.models import SalePayment
    acct = _role_account(organisation, "undeposited_funds_account")
    if acct is None:
        return None
    sub = sum((p.cash_received for p in SalePayment.objects.filter(
        organisation=organisation, method="cheque", cheque_status="undeposited", amount__gt=0,
    ).exclude(invoice__status="voided")), Z)
    return {"control": _balance(acct), "subledger": sub, "detail": "Cheques received and not yet banked."}


@register_control_check("gateway_clearing", "Gateway clearing (card money not yet settled)")
def _check_gateway(organisation):
    from apps.payments.gateway_settlement import unsettled_payments
    acct = _role_account(organisation, "gateway_clearing_account")
    if acct is None:
        return None
    # Every unsettled card receipt counts, even on a voided invoice: its money stays in clearing until the
    # refund is confirmed as paid ("pending at provider"). Refunds already paid back out of clearing
    # come off, whether the invoice is live or voided.
    from apps.payments.gateway_settlement import refunded_from_clearing
    pays = list(unsettled_payments(organisation))
    refunded = refunded_from_clearing(organisation, [p.id for p in pays])
    sub = sum((p.cash_received for p in pays), Z) - sum(refunded.values(), Z)
    return {"control": _balance(acct), "subledger": sub, "detail": "Card payments the provider has not paid out yet."}
