"""
One backstop for the period lock: no dated financial record can be saved into a
locked month (and so into a closed year), whichever code path creates it.

The services still check up front for a clean refusal; this catches the paths
that save a document without ever reaching the ledger (an unmapped account, a
draft, a new endpoint). A posting grant held by the acting user is honoured.
"""
from contextvars import ContextVar

from django.apps import apps
from django.db.models.signals import pre_save
from django.utils import timezone

from .exceptions import PeriodLockedError

_current_request = ContextVar('period_guard_request', default=None)

# model label -> the field that dates it (None: it happens "now")
DATED_MODELS = {
    'accounting.JournalEntry': 'entry_date',
    'accounting.AssetTransfer': 'transfer_date',
    'accounting.AssetRevaluation': 'revaluation_date',
    'sales.Invoice': 'issue_date',
    'sales.SalePayment': None,
    'sales.SaleReturn': 'return_date',
    'sales.SaleWithholding': 'withheld_on',
    'sales.BankDeposit': 'deposit_date',
    'bills.Bill': 'issue_date',
    'bills.BillPayment': 'payment_date',
    'expenses.Expense': 'expense_date',
    'purchases.PurchaseReturn': 'return_date',
    'customers.CustomerDebit': 'debit_date',
    'customers.StoreCreditMovement': 'entry_date',
    'credits.CreditTransaction': None,
    'tax.WHTRemittance': 'remitted_on',
    'payments.GatewaySettlement': 'settlement_date',
    'inventory.StockMovement': None,
}
# Only these stock movements post to the ledger on their own; the rest are
# covered by their document, or (transfers) change no balance.
_GUARDED_MOVEMENTS = ('adjustment_in', 'adjustment_out')

_ACTOR_FIELDS = ('posted_by', 'created_by', 'recorded_by', 'received_by', 'processed_by')


class PeriodGuardMiddleware:
    """Remembers the request so the guard can see who is acting (posting grants)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _current_request.set(request)
        try:
            return self.get_response(request)
        finally:
            _current_request.reset(token)


def _actors(instance):
    request = _current_request.get()
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        yield user
    for name in _ACTOR_FIELDS:
        if getattr(instance, f'{name}_id', None):
            yield getattr(instance, name)


def _guard(sender, instance, raw=False, update_fields=None, **kwargs):
    if raw or not instance.organisation_id:
        return
    if sender._meta.label == 'inventory.StockMovement' and instance.movement_type not in _GUARDED_MOVEMENTS:
        return
    field = DATED_MODELS[sender._meta.label]
    if instance._state.adding:
        value = getattr(instance, field) if field else None
    else:
        # An existing record is only checked when its date is being moved.
        if not field or (update_fields is not None and field not in update_fields):
            return
        value = getattr(instance, field)
        old = sender._base_manager.filter(pk=instance.pk).values_list(field, flat=True).first()
        if old is None or str(old) == str(value):
            return

    from .models import FinancialPeriod
    from .services import AccountingService

    on = AccountingService._coerce_date(value) if value else timezone.localdate()
    period = FinancialPeriod.objects.filter(
        organisation_id=instance.organisation_id, year=on.year, month=on.month, is_locked=True,
    ).first()
    if period is None:
        return
    if any(AccountingService._has_active_grant(period, user) for user in _actors(instance)):
        return
    raise PeriodLockedError(AccountingService.period_lock_message(period))


def connect():
    for label in DATED_MODELS:
        pre_save.connect(_guard, sender=apps.get_model(label), dispatch_uid=f'period_guard:{label}')
