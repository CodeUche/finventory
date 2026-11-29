"""Daily control checks added by the purchases-and-tax work (see apps/accounting/control_checks.py).

* GRNI: the ledger balance of Goods Received Not Invoiced must equal what the purchase orders say is
  received but not yet invoiced.
* WHT Payable: the ledger balance must equal the tax withheld from suppliers and not yet paid over.
"""
from decimal import Decimal

from django.db.models import F, Sum

from apps.accounting.control_checks import register_control_check

Z = Decimal("0")


@register_control_check("grni", "Goods received not invoiced")
def _grni(organisation):
    from apps.accounting.foundation_accounts import grni_account
    from apps.accounting.exceptions import GLAccountNotConfigured
    from apps.accounting.services import AccountingService
    from apps.purchases.models import PurchaseOrder
    try:
        acct = grni_account(organisation)
    except GLAccountNotConfigured:
        return None
    sub = PurchaseOrder.objects.filter(
        organisation=organisation, supplier__isnull=False, billed_before_receipt=False,
    ).aggregate(r=Sum("grni_value_received"), b=Sum("grni_value_billed"))
    return {"control": AccountingService._ledger_balance(acct),
            "subledger": Decimal(str(sub["r"] or 0)) - Decimal(str(sub["b"] or 0)),
            "detail": "Goods received on purchase orders that the supplier has not invoiced."}


@register_control_check("wht_payable", "Withholding tax payable (suppliers)")
def _wht_payable(organisation):
    from apps.accounting.foundation_accounts import wht_payable_account
    from apps.accounting.exceptions import GLAccountNotConfigured
    from apps.accounting.services import AccountingService
    from apps.tax.models import WHTDeduction
    try:
        acct = wht_payable_account(organisation)
    except GLAccountNotConfigured:
        return None
    sub = WHTDeduction.objects.filter(organisation=organisation, status=WHTDeduction.WITHHELD).aggregate(t=Sum("wht_amount"))["t"]
    return {"control": AccountingService._ledger_balance(acct), "subledger": Decimal(str(sub or 0)),
            "detail": "Tax withheld from supplier payments and not yet paid over."}
