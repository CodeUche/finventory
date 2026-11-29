"""Control checks for customer money, registered with apps.accounting.control_checks (GL Health + the daily run)."""

from apps.accounting.control_checks import register_control_check


@register_control_check("customer_deposits", "Customer deposits (store credit + money held for undelivered sales)")
def _check_customer_deposits(organisation):
    from .store_credit import deposits_reconciliation
    r = deposits_reconciliation(organisation)
    detail = "Store-credit balances plus what is held for goods not yet delivered."
    if r["drift"]:
        detail += f" {len(r['drift'])} customer balance(s) differ from their ledger rows."
    return {"control": r["control"], "subledger": r["subledger"], "detail": detail}


@register_control_check("refunds_payable", "Customer refunds payable (money still owed back)")
def _check_refunds_payable(organisation):
    from apps.sales.refunds import refunds_payable_reconciliation
    r = refunds_payable_reconciliation(organisation)
    return {"control": r["control"], "subledger": r["subledger"],
            "detail": "Refunds that are pending at the provider or failed."}
