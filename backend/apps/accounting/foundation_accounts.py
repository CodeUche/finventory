"""
0.4.3 foundation accounts: the extra GL accounts and mapping roles that the
customer-money, purchases/tax and cash-handling work needs.

What lives here
---------------
* FOUNDATION_ACCOUNTS  the single list: mapping role, preferred code, name,
                       account type, and how to recognise an account the
                       organisation already has for that purpose.
* ensure_foundation_accounts(org)   create what is missing and map each role
                       where the mapping is still empty. Safe to run any number
                       of times, for any organisation (additive only).
* fill_foundation_roles(mapping, org)   map roles to accounts that already
                       exist (never creates accounts). Used when a mapping row
                       is first created.
* one accessor per role (wht_receivable_account(org) ...). Each returns the
  mapped Account or raises GLAccountNotConfigured naming the role, exactly like
  AccountMappingService.resolve.

Rules this module keeps
-----------------------
* Never renumbers, renames or edits an existing account.
* Never overwrites a mapping that is already set (an organisation's own choice
  always wins).
* If a proposed code is already used by a different account, the next free code
  is used (code+1 ... code+9). An account the organisation already has for the
  same purpose (same name, or an agreed keyword) is adopted instead of making a
  duplicate. Both the second run and a rolling deploy find the same account.
* Accounts are normal postable accounts (not control accounts) so an accountant
  can still key a documented opening entry by hand.
"""

import logging
from dataclasses import dataclass, field

from django.db import IntegrityError, transaction

from .models import Account, AccountMapping, AccountSubType, AccountType, DEFAULT_GROUP_FOR_TYPE, normal_balance_for_type

logger = logging.getLogger(__name__)

CODE_SEARCH_WIDTH = 10  # preferred code, then +1 ... +9


@dataclass(frozen=True)
class FoundationAccount:
    role: str                 # AccountMapping field name
    code: str                 # preferred code
    name: str
    account_type: str
    sub_type: str = ""        # AccountSubType name (looked up, never created here)
    # Take over an account that already sits on this exact code with the same
    # type (for roles whose account is already in the default chart).
    adopt_code: bool = False
    # Take over an existing active account of the same type whose name contains
    # one of these (lower-case) phrases, instead of creating a new one.
    keywords: tuple = field(default_factory=tuple)
    description: str = ""
    # False: the account is created (and found by its accessor) but the mapping
    # role is NOT filled automatically, because filling it changes how existing
    # postings land. Delivery income is the one such role today: mapping it moves
    # every sale's delivery charge off plain revenue. The delivery work package
    # turns this on when it rewrites those postings and their tests.
    map_by_default: bool = True


FOUNDATION_ACCOUNTS = (
    FoundationAccount(
        "wht_receivable_account", "1470", "WHT Receivable", AccountType.ASSET, "Other Current Asset",
        keywords=("wht receivable", "withholding tax receivable", "withholding tax credit"),
        description="Tax a customer withheld from our invoice. A current tax asset until the certificate "
                    "arrives. (1450 is already Employee Salary Advances.)"),
    FoundationAccount(
        "customer_refunds_payable_account", "2060", "Customer Refunds Payable", AccountType.LIABILITY,
        "Short Term Liabilities", keywords=("customer refunds payable", "refunds payable"),
        description="Money we owe a customer back until it is actually paid out."),
    FoundationAccount(
        "grni_account", "2070", "Goods Received Not Invoiced (GRNI)", AccountType.LIABILITY,
        "Short Term Liabilities", keywords=("goods received not invoiced", "grni"),
        description="Stock received before the supplier invoice. Cleared when the bill is posted."),
    FoundationAccount(
        "undeposited_funds_account", "1010", "Undeposited Funds", AccountType.ASSET, "Other Current Asset",
        keywords=("undeposited funds", "undeposited cheques"),
        description="Cheques received but not yet banked."),
    FoundationAccount(
        "gateway_clearing_account", "1020", "Gateway Clearing", AccountType.ASSET, "Other Current Asset",
        keywords=("gateway clearing", "payment gateway clearing", "paystack clearing"),
        description="Card / online payments taken but not yet settled into the bank."),
    FoundationAccount(
        "gateway_fees_account", "6510", "Payment Gateway Fees", AccountType.EXPENSE, "Finance Expenses",
        keywords=("gateway fee", "payment processing fee", "paystack fee"),
        description="Fees the payment gateway keeps out of each settlement."),
    FoundationAccount(
        "shipping_income_account", "4090", "Delivery Income", AccountType.REVENUE, "Sales Income",
        keywords=("delivery", "shipping", "freight", "carriage"),
        description="Delivery charged to customers, kept apart from product sales.",
        map_by_default=False),
    FoundationAccount(
        "casualty_loss_account", "6900", "Casualty and Other Losses", AccountType.EXPENSE, "Overhead Expenses",
        keywords=("casualty",),
        description="Fire, theft, flood and similar losses. Its own line on the Profit & Loss, outside "
                    "cost of sales and outside operating expenses."),
    FoundationAccount(
        "wht_account", "2400", "WHT Payable", AccountType.LIABILITY, "Short Term Liabilities",
        adopt_code=True, keywords=("wht payable", "withholding tax payable"),
        description="Tax we withheld from suppliers and still owe to the tax authority."),
    FoundationAccount(
        "income_tax_payable_account", "2150", "Income Tax Payable", AccountType.LIABILITY, "Short Term Liabilities",
        keywords=("income tax payable", "company income tax", "corporate income tax", "cit payable"),
        description="Company income tax owed."),
    FoundationAccount(
        "opening_balance_equity_account", "3900", "Take-On Suspense / Opening Balance Equity", AccountType.EQUITY,
        "Take-On Suspense/Beginning Balance", adopt_code=True,
        keywords=("opening balance equity", "take-on suspense"),
        description="The other side of documented opening entries."),
)

ROLES = tuple(spec.role for spec in FOUNDATION_ACCOUNTS)
_BY_ROLE = {spec.role: spec for spec in FOUNDATION_ACCOUNTS}


# ── finding / creating ──────────────────────────────────────────────────────

def _live_accounts(organisation):
    return list(Account.objects.filter(organisation=organisation, is_deleted=False))


def _find_existing(spec, accounts):
    """The organisation's own account for this purpose, or None."""
    active = [a for a in accounts if a.is_active and a.account_type == spec.account_type]
    wanted = spec.name.strip().lower()
    for a in active:
        if (a.name or "").strip().lower() == wanted:
            return a
    if spec.adopt_code:
        for a in active:
            if a.code == spec.code:
                return a
    for a in active:
        low = (a.name or "").lower()
        if any(kw in low for kw in spec.keywords):
            return a
    return None


def _free_code(spec, taken_codes):
    base = int(spec.code)
    for i in range(CODE_SEARCH_WIDTH):
        candidate = str(base + i)
        if candidate not in taken_codes:
            return candidate
    raise RuntimeError(f"No free account code from {spec.code} to {base + CODE_SEARCH_WIDTH - 1}")


def _create(organisation, spec, accounts):
    taken = {a.code for a in accounts}
    sub = AccountSubType.objects.filter(
        organisation=organisation, name=spec.sub_type,
        account_group=DEFAULT_GROUP_FOR_TYPE[spec.account_type]).first() if spec.sub_type else None
    for _ in range(3):
        code = _free_code(spec, taken)
        try:
            with transaction.atomic():
                return Account.objects.create(
                    organisation=organisation, code=code, name=spec.name,
                    account_type=spec.account_type,
                    account_group=DEFAULT_GROUP_FOR_TYPE[spec.account_type],
                    sub_type=sub, description=spec.description,
                    normal_balance=normal_balance_for_type(spec.account_type),
                    is_system=True,
                )
        except IntegrityError:
            # Lost a race on (organisation, code): somebody just made this code.
            taken.add(code)
            again = _find_existing(spec, _live_accounts(organisation))
            if again is not None:
                return again
    raise RuntimeError(f"Could not create account for {spec.role}")


def ensure_foundation_accounts(organisation, *, create_mapping=True):
    """Create every missing foundation account for one organisation and map each
    role where the mapping is still empty.

    Idempotent and additive. Returns a report:
      {"created": [(role, code)], "adopted": [(role, code)],
       "mapped": [(role, code)], "kept": [(role, code)]}
    where "kept" are roles whose mapping was already set (left untouched).

    The caller must already be inside the organisation's tenant context when
    running outside a request (see apps.core.tenant_context.organisation_context).
    """
    accounts = _live_accounts(organisation)
    report = {"created": [], "adopted": [], "mapped": [], "kept": []}
    mapping = AccountMapping.objects.filter(organisation=organisation).first()
    if mapping is None and create_mapping:
        from .services import AccountMappingService
        mapping = AccountMappingService.get_or_create_mapping(organisation)

    changed = False
    for spec in FOUNDATION_ACCOUNTS:
        already = getattr(mapping, f"{spec.role}_id", None) if mapping is not None else None
        if already:
            # The organisation's own choice stands: nothing to add or change.
            report["kept"].append((spec.role, _code_of(accounts, already)))
            continue
        acct = _find_existing(spec, accounts)
        if acct is not None:
            report["adopted"].append((spec.role, acct.code))
        else:
            acct = _create(organisation, spec, accounts)
            accounts.append(acct)
            report["created"].append((spec.role, acct.code))
        if mapping is not None and spec.map_by_default:
            setattr(mapping, spec.role, acct)
            changed = True
            report["mapped"].append((spec.role, acct.code))
    if changed:
        mapping.save()
    return report


def _code_of(accounts, account_id):
    for a in accounts:
        if a.id == account_id:
            return a.code
    return ""


def claimed_by_foundation(accounts, except_role=None):
    """Ids of accounts that belong to a foundation role (other than except_role).
    The older auto-fill keyword hints must not grab them: "Gateway Clearing"
    contains "clearing", which is also a Goods-In-Transit hint, and would
    otherwise be auto-mapped as goods in transit."""
    claimed = set()
    for spec in FOUNDATION_ACCOUNTS:
        if spec.role == except_role and spec.map_by_default:
            continue
        acct = _find_existing(spec, accounts)
        if acct is not None:
            claimed.add(acct.id)
    return claimed


def fill_foundation_roles(mapping, organisation):
    """Map empty foundation roles to accounts the organisation ALREADY has.
    Never creates an account. Called when a mapping row is first created (after
    the usual auto-fill), so a brand-new organisation is mapped from its seeded
    chart. Does not save; the caller saves."""
    accounts = _live_accounts(organisation)
    for spec in FOUNDATION_ACCOUNTS:
        if not spec.map_by_default or getattr(mapping, f"{spec.role}_id", None):
            continue
        acct = _find_existing(spec, accounts)
        if acct is not None:
            setattr(mapping, spec.role, acct)


# ── accessors: one call per account, for the later work packages ────────────

def _role(organisation, role):
    from .services import AccountMappingService
    return AccountMappingService.resolve(organisation, role)


def wht_receivable_account(organisation):
    """WHT Receivable: tax our customers withheld (current tax asset)."""
    return _role(organisation, "wht_receivable_account")


def customer_refunds_payable_account(organisation):
    """Customer Refunds Payable (2060): refunds owed, not yet paid out."""
    return _role(organisation, "customer_refunds_payable_account")


def grni_account(organisation):
    """Goods Received Not Invoiced: stock received, supplier bill not yet posted."""
    return _role(organisation, "grni_account")


def undeposited_funds_account(organisation):
    """Undeposited Funds: cheques received but not banked."""
    return _role(organisation, "undeposited_funds_account")


def gateway_clearing_account(organisation):
    """Gateway Clearing: card / online money not yet settled to the bank."""
    return _role(organisation, "gateway_clearing_account")


def gateway_fees_account(organisation):
    """Payment Gateway Fees (expense)."""
    return _role(organisation, "gateway_fees_account")


def delivery_income_account(organisation):
    """Delivery Income (the existing shipping_income_account role).

    Until the delivery work package switches the mapping on, the role stays
    empty on purpose (sales keep posting delivery to plain revenue). So this
    returns the mapped account, else the organisation's Delivery Income account
    created by ensure_foundation_accounts, else raises GLAccountNotConfigured.
    """
    from .exceptions import GLAccountNotConfigured
    try:
        return _role(organisation, "shipping_income_account")
    except GLAccountNotConfigured:
        spec = _BY_ROLE["shipping_income_account"]
        acct = _find_existing(spec, _live_accounts(organisation))
        if acct is None:
            raise
        return acct


def casualty_loss_account(organisation):
    """Casualty and Other Losses (own P&L line)."""
    return _role(organisation, "casualty_loss_account")


def wht_payable_account(organisation):
    """WHT Payable: tax we withheld from suppliers (the existing wht_account role)."""
    return _role(organisation, "wht_account")


def income_tax_payable_account(organisation):
    """Income Tax Payable."""
    return _role(organisation, "income_tax_payable_account")


def opening_balance_equity_account(organisation):
    """Opening Balance Equity (Take-On Suspense, 3900 by default)."""
    return _role(organisation, "opening_balance_equity_account")
